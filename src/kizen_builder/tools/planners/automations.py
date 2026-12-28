"""Plan creation/update for automations.

Wire format (reverse-engineered from captured UI payloads):

* Steps are linked via ``parent_key``. Branches under a ``condition``/``goal``
  step set ``parent_yes_no: "yes"|"no"`` on the FIRST step of each branch.
  Linear successors leave ``parent_yes_no`` empty.
* The condition step's ``yes_step_ids`` field is NEVER used — that field
  returns HTTP 500 in the live API.
* Step and trigger ``key``s are client-supplied strings, scoped to one PUT —
  they only need to be unique within that payload. Identity that persists
  *across* PUTs (and with it, execution history) is carried by ``id``, not
  ``key``: a step/trigger whose spec sets ``id`` gets that same id echoed
  back and keeps it; one that doesn't gets a fresh server-assigned id every
  time. This is a deliberate no-state-file model: we don't track step UUIDs
  across sessions ourselves, but a spec authored from a live read (e.g.
  seeded from ``kizen automations show``, which round-trips ``id``) can opt
  in.
* Read responses expand reference fields (``field_to_modify``,
  ``target_custom_object``, ``activity_type``, etc.) into full ``{id, name,
  …}`` objects. Writes take just the bare UUID for those fields.

The action/trigger config Pydantic models are configured with
``extra="allow"`` (see :mod:`kizen_builder.models.spec`), so they accept
both human-authored specs (``api_name`` refs, ``field_refs``) and the
richer shapes returned by the live API (full reference objects with
``id``/``name``/etc.). The dispatch normalizes either input to wire form.

Each step type's payload-builder accepts the union of those two shapes and
applies known wire-format transformations:

* fields with ``_ref: "object.field"`` get resolved to UUIDs via the
  :class:`LiveContext`;
* nested reference objects (``{id, name, …}``) get reduced to ``{id: uuid}``
  or to bare UUID strings, depending on the wire field;
* read-only fields (``id`` on action items, ``stats``, ``has_error``,
  ``deleted``, ``related_*`` metadata) get stripped.

Adding a new step type means: write a builder function, declare the block
keys it reads with :func:`honours` (or :func:`honours_all`), add it to
:data:`_STEP_BUILDERS`. Same for triggers.
"""

from __future__ import annotations

import json
import re
import shlex
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from kizen_builder.api import references as ref_api
from kizen_builder.api.client import KizenAPIError
from kizen_builder.config import load_env_config
from kizen_builder.filtering import VariableReferenceError
from kizen_builder.models.spec import (
    AutomationDef,
    AutomationStepDef,
    AutomationTriggerDef,
)
from kizen_builder.models.spec.automations_actions_code import FIXED_DATA_TYPES
from kizen_builder.models.spec.automations_triggers import (
    RETIRED_WEBHOOK_AUTH_KEYS,
    trigger_config_field,
)
from kizen_builder.tools import merge_fields
from kizen_builder.tools import references as ref_tools
from kizen_builder.tools.automations import get_automation, list_automations
from kizen_builder.tools.business_apps import (
    did_you_mean,
    key_for_base,
    read_installs,
    viewer_previews,
)
from kizen_builder.tools.findings import Finding, SpecProblems
from kizen_builder.tools.objects import get_object
from kizen_builder.tools.plans import Plan, PlanError, PlanOperation
from kizen_builder.utils import is_uuid, match_option

if TYPE_CHECKING:
    from kizen_builder.tools.automation_check import CheckedSpec

# ---------------------------------------------------------------------------
# Live-context cache (fetched once per plan call)
# ---------------------------------------------------------------------------


class LiveContext:
    """All the live lookups one plan call needs.

    Lazy: only the lookups that are actually referenced hit the API. Keeps
    typical plan calls down to one ``list_automations`` (collision check)
    plus one ``get_object`` for the target.
    """

    def __init__(self) -> None:
        self.env = load_env_config().name
        # Namespaced by key, not just by object api_name: plain api_name keys
        # hold the object dict, `__fields__{api_name}` keys hold that
        # object's fields list (see `_fields_with_options`) — hence `Any`
        # rather than a single value shape.
        self._objects_by_api: dict[str, Any] = {}
        self._automations_by_api: dict[str, dict[str, Any]] | None = None
        self._folders: list[dict[str, Any]] | None = None
        self._secret_descriptions: dict[str, str] | None = None
        self._step_pickers: dict[str, list[dict[str, Any]]] = {}
        self._activity_types: dict[str, str] = {}
        self._plugin_installs: dict[str, Any] | None = None
        self._business_apps: list[dict[str, Any]] = []
        self._plugin_installs_read = False
        # `diff` previews an update without refusing a step Kizen would
        # reject, so it warns instead: an inactive start_automation target,
        # a plugin step Kizen would reject, or a deprecated model (collected
        # in `deprecated_models` by key).
        self.refuse_unsaveable_steps = True
        self.deprecated_models: dict[str, str] = {}
        # The live return variables an update keeps when its spec leaves
        # `is_return_variable` out (`_kept_return_variable`), by name.
        self.live_return_variables: set[str] = set()
        # The live steps an update matches, by id: a plugin step that still
        # runs the same step keeps its live secrets instead of getting the
        # declared ones.
        self.live_steps: dict[str, dict[str, Any]] = {}
        # Why a plugin step (by key) wasn't granted a secret its app declares.
        self.secret_warnings: dict[str, list[str]] = {}

    def mcp_server_uuid(self, api_name: str) -> str:
        """UUID of an MCP server a call_llm step can attach, by api_name."""
        from kizen_builder.api.automations import list_mcp_step_options

        options = self._step_picker("mcp_servers", list_mcp_step_options)
        match = next((o for o in options if o.get("api_name") == api_name), None)
        if match is None:
            available = ", ".join(str(o.get("api_name")) for o in options)
            raise PlanError(
                f"MCP server '{api_name}' isn't one a Call LLM step can attach "
                f"in '{self.env}'. Available: {available or '(none)'}"
            )
        return match["id"]

    def service_account_uuid(self, name: str) -> str:
        """UUID of a service account a call_llm step can run its tools as,
        by name: a user-made account has no api_name."""
        from kizen_builder.api.automations import list_run_tools_as_options

        options = self._step_picker("run_tools_as", list_run_tools_as_options)
        matches = [o for o in options if o.get("name") == name]
        if not matches:
            available = ", ".join(str(o.get("name")) for o in options)
            raise PlanError(
                f"service account '{name}' can't run a Call LLM step's tools "
                f"in '{self.env}'. Available: {available or '(none)'}"
            )
        if len(matches) > 1:
            ids = ", ".join(m["id"] for m in matches)
            raise PlanError(
                f"service account name '{name}' matches {len(matches)} accounts "
                f"in '{self.env}': {ids}. Use the id instead."
            )
        return matches[0]["id"]

    def llm_models(self) -> list[dict[str, Any]]:
        """The business's LLM catalog, one row per (provider, model)."""
        from kizen_builder.api.automations import get_metadata, llm_model_rows

        return self._step_picker(
            "llm_models", lambda client: llm_model_rows(get_metadata(client))
        )

    def llm_plugin_app_id(self, model_name: str) -> str:
        """The business plugin app (provider install) that runs ``model_name``."""
        rows = self.llm_models()
        row = next((r for r in rows if r["model_value"] == model_name), None)
        if (
            row is None
            and model_name.startswith("kizen/")
            and not any(r["provider_name"] == "kizen" for r in rows)
        ):
            row = {"provider_name": "kizen", "business_plugin_app_id": None}
        if row is None:
            raise PlanError(
                f"model '{model_name}' isn't enabled in '{self.env}'. Run kizen "
                "automations llm-models for the models this business can use."
            )
        if not row["business_plugin_app_id"]:
            app = (
                "Kizen AI" if row["provider_name"] == "kizen" else row["provider_name"]
            )
            raise PlanError(
                f"'{model_name}' needs the {app} app, which isn't installed in "
                f"'{self.env}'. Install {app} from the business's plugin settings, "
                "then plan again."
            )
        return row["business_plugin_app_id"]

    def plugin_installs(self) -> dict[str, Any] | None:
        """Each install's bootstrap entry by api_name, or None when it can't be
        read: the plugin-step checks only advise, and Kizen checks again."""
        if not self._plugin_installs_read:
            self._plugin_installs_read = True
            try:
                bootstrap, self._business_apps = read_installs()
            except KizenAPIError:
                bootstrap = {}
            self._plugin_installs = bootstrap or None
        return self._plugin_installs

    def business_apps(self) -> list[dict[str, Any]]:
        """The business's own apps, read with `plugin_installs`."""
        self.plugin_installs()
        return self._business_apps

    def _step_picker(
        self, name: str, fetch: Callable[[Any], list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        if name not in self._step_pickers:
            from kizen_builder.api.client import KizenClient

            with KizenClient(load_env_config()) as client:
                self._step_pickers[name] = fetch(client)
        return self._step_pickers[name]

    def object_uuid(self, api_name: str) -> str:
        return self.object_data(api_name)["id"]

    def field_uuid(self, object_api_name: str, field_api_name: str) -> str:
        try:
            self.object_data(object_api_name)
        except PlanError as e:
            ref = f"{object_api_name}.{field_api_name}"
            if object_api_name in merge_fields.RESERVED_NAMESPACES:
                problem = (
                    f"'{object_api_name}' is a merge-field namespace, not an object"
                )
            else:
                problem = f"no object '{object_api_name}' in '{self.env}'"
            raise PlanError(
                f"field '{ref}': {problem}. A field reference names the object "
                f"by its api_name, e.g. 'client_client.{field_api_name}' for "
                "Contacts; kizen objects list shows them."
            ) from e
        return self._field(object_api_name, field_api_name)["id"]

    def field_data(self, object_api_name: str, field_api_name: str) -> dict[str, Any]:
        """Return the full live field record (id, field_type, options, …) with options populated."""
        # The top-level get_object response often omits options; use the /fields endpoint.
        fields = self._fields_with_options(object_api_name)
        match = next(
            (
                f
                for f in fields
                if f.get("name") == field_api_name
                or f.get("api_name") == field_api_name
            ),
            None,
        )
        if match:
            return match
        # Fall back to the object-level data (id/type without options)
        return self._field(object_api_name, field_api_name)

    def field_by_id(self, object_ref: str, field_id: str) -> dict[str, Any] | None:
        """The live field with this UUID on an object (api_name or UUID)."""
        fields = self._fields_with_options(object_ref)
        return next((f for f in fields if f.get("id") == field_id), None)

    def _fields_with_options(self, object_ref: str) -> list[dict[str, Any]]:
        cache_key = f"__fields__{object_ref}"
        if cache_key not in self._objects_by_api:
            obj_id = (
                object_ref
                if is_uuid(object_ref)
                else self.object_data(object_ref)["id"]
            )
            from kizen_builder.api import custom_objects as co_api
            from kizen_builder.api.client import KizenClient

            cfg = load_env_config()
            with KizenClient(cfg) as client:
                self._objects_by_api[cache_key] = co_api.list_fields(client, obj_id)
        return self._objects_by_api[cache_key]

    def _field(self, object_api_name: str, field_api_name: str) -> dict[str, Any]:
        obj = self.object_data(object_api_name)
        match = next(
            (f for f in obj["fields"] if f["api_name"] == field_api_name), None
        )
        if match is None:
            available = [f["api_name"] for f in obj["fields"]]
            raise PlanError(
                f"field '{field_api_name}' not found on '{object_api_name}' in "
                f"'{self.env}'. Available: {available}"
            )
        return match

    def find_relationship_field(
        self, from_object_api: str, to_object_api: str
    ) -> str | None:
        """UUID of the single relationship field on ``from_object_api`` that
        points at ``to_object_api``, for auto-detecting an LLM destination's
        relationship hop. Returns None if there are zero or more than one
        candidate — ambiguous cases must name the hop explicitly.
        """
        obj = self.object_data(from_object_api)
        matches = [
            f for f in obj["fields"] if f.get("relation_target") == to_object_api
        ]
        return matches[0]["id"] if len(matches) == 1 else None

    def automation_uuid(self, api_name: str) -> str | None:
        rec = next((a for a in self.automations() if a["api_name"] == api_name), None)
        return rec["id"] if rec else None

    def automations(self) -> list[dict[str, Any]]:
        """Every live automation's `list_automations` row (id, api_name, active, …)."""
        if self._automations_by_api is None:
            self._automations_by_api = {a["api_name"]: a for a in list_automations()}
        return list(self._automations_by_api.values())

    def activity_type_uuid(self, identifier: str) -> str:
        """UUID of an activity type, by api_name or UUID."""
        if identifier not in self._activity_types:
            from kizen_builder.api.client import KizenClient
            from kizen_builder.tools.activities import resolve_activity_id

            with KizenClient(load_env_config()) as client:
                try:
                    self._activity_types[identifier] = resolve_activity_id(
                        client, identifier
                    )[0]
                except LookupError as e:
                    raise PlanError(
                        f"activity type '{identifier}' not found — kizen "
                        "activities list shows the api_names"
                    ) from e
        return self._activity_types[identifier]

    def folder(self, identifier: str) -> dict[str, Any]:
        """The live automation folder with this name or UUID."""
        if self._folders is None:
            self._folders = _live_folders()
        return _find_folder(identifier, self._folders)

    def folder_uuid(self, identifier: str) -> str:
        return str(self.folder(identifier)["id"])

    def integration_secret_description(self, api_name: str) -> str | None:
        """The secret's description, the label the UI gives its merge field.
        An unknown name returns None; the server's 400 names it."""
        return self._secrets().get(api_name)

    def integration_secret_names(self) -> set[str] | None:
        """Every secret on the business, or None when the list can't be read."""
        try:
            return set(self._secrets())
        except KizenAPIError:
            return None

    def _secrets(self) -> dict[str, str]:
        if self._secret_descriptions is None:
            from kizen_builder.api.client import KizenClient
            from kizen_builder.api.integration_secrets import list_integration_secrets

            with KizenClient(load_env_config()) as client:
                self._secret_descriptions = {
                    s["api_name"]: s.get("description") or s["api_name"]
                    for s in list_integration_secrets(client)
                }
        return self._secret_descriptions

    def filter_group_uuid(self, object_api_name: str, identifier: str) -> str:
        """UUID of a saved filter group on ``object_api_name`` by name or UUID."""
        from kizen_builder.api.saved_views import FILTER_GROUPS_BASE
        from kizen_builder.tools import saved_views

        try:
            return saved_views.find_saved_view(
                object_api_name, FILTER_GROUPS_BASE, identifier
            )["id"]
        except LookupError as e:
            raise PlanError(str(e)) from e

    def form_uuid(self, identifier: str) -> str:
        return self._form_survey_uuid(identifier, base_path="/api/forms")

    def survey_uuid(self, identifier: str) -> str:
        return self._form_survey_uuid(identifier, base_path="/api/surveys")

    def _form_survey_uuid(self, identifier: str, *, base_path: str) -> str:
        from kizen_builder.api.client import KizenClient
        from kizen_builder.tools.forms import resolve_form_id

        cfg = load_env_config()
        with KizenClient(cfg) as client:
            try:
                form_id, _name = resolve_form_id(client, base_path, identifier)
            except LookupError as e:
                raise PlanError(str(e)) from e
        return form_id

    def object_data(self, api_name: str) -> dict[str, Any]:
        """The full live object record (id, display_name, fields, …).

        Not private: `merge_fields.py`'s objectname resolver needs it from
        outside this class (an object's `display_name` is the `objectname`
        merge-field spans carry for a real custom-object namespace).
        """
        if api_name not in self._objects_by_api:
            try:
                self._objects_by_api[api_name] = get_object(api_name)
            except (LookupError, KizenAPIError) as e:
                if isinstance(e, KizenAPIError) and e.status_code != 404:
                    raise
                raise PlanError(f"object '{api_name}' not found: {e}") from e
        return self._objects_by_api[api_name]


# ---------------------------------------------------------------------------
# Public planners
# ---------------------------------------------------------------------------


def plan_create_automation(automation: dict[str, Any] | AutomationDef) -> Plan:
    """Plan the creation of one automation.

    Pulls live state to verify the target_object exists, resolves field
    references, and refuses if an automation with the same api_name is
    already present.
    """
    checked = _checked(automation)
    auto = checked.auto
    ctx = LiveContext()
    env = ctx.env

    existing = next(
        (a for a in list_automations() if a["api_name"] == auto.api_name),
        None,
    )
    if existing is not None:
        raise PlanError(
            f"automation '{auto.api_name}' already exists "
            f"(uuid {existing['id']}). Use plan_update_automation."
        )

    # A create spec has no live state to preserve against, so an omitted
    # `active` resolves to False — the documented "author inactive, then
    # activate" default (docs/specs/automation.md).
    if auto.active is None:
        auto = auto.model_copy(update={"active": False})

    payload = _build_automation_payload(auto, ctx, checked.warnings)
    # Required once the automation has a Return Values step (confirmed live
    # 2026-12-08); skip is what Kizen's builder saves.
    if any(s["type"] == "return_values" for s in payload["steps"]):
        payload.setdefault("repeated_return_behavior", "skip")
    return Plan.build(
        env=env,
        summary=f"Create automation '{auto.api_name}'",
        operations=[
            PlanOperation(
                action="create",
                kind="automation",
                key=auto.api_name,
                preview={
                    **_automation_preview(env, auto, payload, ctx, checked),
                    **_folder_preview(auto, ctx),
                },
                payload=payload,
            )
        ],
    )


def plan_update_automation(automation: dict[str, Any] | AutomationDef) -> Plan:
    """Plan an update to an existing automation."""
    checked = _checked(automation)
    auto = checked.auto
    ctx = LiveContext()
    env = ctx.env

    existing = next(
        (a for a in list_automations() if a["api_name"] == auto.api_name),
        None,
    )
    if existing is None:
        raise PlanError(
            f"no automation with api_name '{auto.api_name}'. "
            "Use plan_create_automation."
        )

    # Pull the full live automation: PUT replaces the whole entity, so the
    # payload must carry server-managed state, and the revision must be known
    # at plan time so the previewed payload is exactly what apply sends.
    current = get_automation(auto.api_name)["raw"]
    mark_recreated_secrets(current, ctx.integration_secret_names)
    if isinstance(automation, dict):
        from kizen_builder.tools.automation_check import refuse_new_merge_fields

        checked.warnings = refuse_new_merge_fields(
            automation, current.get("steps") or [], checked.warnings
        )

    # An omitted `active` preserves whatever the live automation already is,
    # rather than defaulting to False — the bug this item fixes. An explicit
    # value in the spec still wins either direction.
    live_active = bool(current.get("active", False))
    resolved_active = auto.active if auto.active is not None else live_active
    auto = auto.model_copy(update={"active": resolved_active})

    payload, keeps_live, unkept = _update_payload(auto, ctx, current, checked.warnings)
    payload["steps"] = omit_unchanged_fallbacks(
        payload["steps"], current.get("steps") or []
    )
    preview = _automation_preview(
        env, auto, payload, ctx, checked, live_active=live_active, current=current
    )
    from kizen_builder.translate import deprecated_model_warnings

    extra = [
        *unkept,
        *deprecated_model_warnings(current, payload["steps"], ctx.llm_models),
    ]
    if extra:
        preview["warnings"] = [*preview.get("warnings", []), *extra]
    preview.update(_folder_preview(auto, ctx, current))
    preview["current_revision"] = current.get("revision")
    if keeps_live:
        preview["keeps_live"] = keeps_live
    return Plan.build(
        env=env,
        summary=f"Update automation '{auto.api_name}'",
        operations=[
            PlanOperation(
                action="update",
                kind="automation",
                key=auto.api_name,
                preview=preview,
                payload=payload,
                existing_uuid=existing["id"],
            )
        ],
    )


def _checked(automation: dict[str, Any] | AutomationDef) -> CheckedSpec:
    """The spec parsed, after the offline checks: a malformed spec raises
    `SpecProblems` with every problem, before any live call."""
    from kizen_builder.tools.automation_check import check_automation

    return check_automation(automation)


def diff_automation(automation: dict[str, Any] | AutomationDef) -> dict[str, Any]:
    """Compare a spec's would-be `update` against the live automation,
    without writing anything — the read-only counterpart to
    `plan_update_automation`.

    Fetches the live automation exactly once and derives both comparison
    sides from that single `current`: the live side via
    `translate.live_to_payload`, the spec side via the same
    `_update_payload` call `plan_update_automation` itself makes (not by
    calling `plan_update_automation`/building a `Plan` a second time, which
    would re-fetch `current` and admit a race). This also guarantees
    `last_revision` matches on both sides by construction. Mirrors
    `plan_update_automation`'s `active` resolution (an omitted `active` in
    the spec means "leave live's value alone," not "set False") so `active`
    only shows a diff when the spec genuinely asks for a flip.

    See `translate.diff_wire_payloads` for the id-first/position-fallback
    step and trigger matching, and the `key`/`parent_key`/`prefix`
    exclusions that keep synthesized-key churn out of the result.
    """
    from kizen_builder.translate import (
        deprecated_model_warnings,
        diff_wire_payloads,
        live_to_payload,
    )

    auto = _checked(automation).auto
    ctx = LiveContext()
    env = ctx.env

    existing = next(
        (a for a in list_automations() if a["api_name"] == auto.api_name),
        None,
    )
    if existing is None:
        raise PlanError(
            f"no automation with api_name '{auto.api_name}'. "
            "Use plan_create_automation."
        )

    current = get_automation(auto.api_name)["raw"]
    mark_recreated_secrets(current, ctx.integration_secret_names)

    live_active = bool(current.get("active", False))
    resolved_active = auto.active if auto.active is not None else live_active
    auto = auto.model_copy(update={"active": resolved_active})

    live_payload = live_to_payload(current)
    _show_stored_data_types(live_payload, current)
    ctx.refuse_unsaveable_steps = False
    spec_payload, _, unkept = _update_payload(auto, ctx, current)
    # Neither side carries the live folder, so a spec that names one would
    # always show a change. Compare against the live folder instead.
    if current.get("folder"):
        live_payload["folder_id"] = current["folder"]["id"]
        spec_payload.setdefault("folder_id", live_payload["folder_id"])

    plugin_problems = (
        _plugin_step_problem(w["key"], w["action_plugin_code_step"], ctx)
        for w in spec_payload["steps"]
        if w.get("type") == "plugin_code_step"
    )
    warnings = [
        *unkept,
        *inactive_start_targets(spec_payload["steps"], ctx.automations()),
        *(p for p in plugin_problems if p),
        *plugin_binding_warnings(spec_payload["steps"], ctx),
        *ctx.deprecated_models.values(),
        *deprecated_model_warnings(
            current, spec_payload["steps"], ctx.llm_models, ctx.deprecated_models
        ),
    ]
    return {
        "env": env,
        "api_name": auto.api_name,
        "id": existing["id"],
        "revision": current.get("revision"),
        "diff": diff_wire_payloads(live_payload, spec_payload),
        **({"warnings": warnings} if warnings else {}),
    }


def _show_stored_data_types(payload: dict[str, Any], raw: dict[str, Any]) -> None:
    """`live_to_payload` sends the fixed data_type, as every write does, so
    put back what is stored: a step saved with another value then diffs as
    the rewrite the update makes."""
    stored = {
        s["id"]: s[_block_field_for(s["step_type"])]["data_type"]
        for s in raw.get("steps") or []
        if s["step_type"] in FIXED_DATA_TYPES
        and (s.get(_block_field_for(s["step_type"])) or {}).get("data_type")
    }
    for step in payload["steps"]:
        if step["id"] in stored:
            step[_block_field_for(step["type"])]["data_type"] = stored[step["id"]]


def _update_payload(
    auto: AutomationDef,
    ctx: LiveContext,
    current: dict[str, Any],
    warnings: list[Finding] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """The PUT body `update` sends and `diff` compares against live, the
    keys of the steps and triggers that keep live settings, and a warning
    per goal trigger whose live settings couldn't be paired and per live
    fallback model the update removes or secret the write drops."""
    ctx.live_return_variables = {
        v["name"]
        for v in current.get("variables") or []
        if v.get("is_return_variable") is True
    }
    ctx.live_steps = {s["id"]: s for s in current.get("steps") or [] if s.get("id")}
    payload = _merge_server_state(
        _build_automation_payload(auto, ctx, warnings), current
    )
    _keep_rule_descriptions_and_layouts(payload, current)
    # The model defaults this to False, which a PUT would write over a live
    # true (confirmed live 2026-10-30).
    if (
        "skip_non_working_days" not in auto.model_fields_set
        and current.get("skip_non_working_days") is not None
    ):
        payload["skip_non_working_days"] = current["skip_non_working_days"]
    # Kizen nulls the behaviour under no_limit; don't send the live one back.
    if auto.concurrency_limit == "no_limit":
        payload.pop("concurrent_execution_behavior", None)
    payload, kept, unkept = _carry_omitted_step_keys(payload, auto, current)
    # The build checked each schema the spec sets, so this finds only kept ones.
    for step in payload["steps"]:
        if step["type"] in _LLM_STEP_TYPES and (
            problem := _output_format_problem(
                step["key"], step[_block_field_for(step["type"])], kept=True
            )
        ):
            raise PlanError(problem)
    live_steps = {s["id"]: s for s in current.get("steps") or [] if s.get("id")}
    for step in payload["steps"]:
        field = _block_field_for(step["type"])
        fallback_kept, removed = _settle_live_fallback(
            step["type"],
            step["key"],
            step.get(field),
            live_steps.get(step.get("id"), {}).get(field),
        )
        if fallback_kept and step["key"] not in kept:
            kept.append(step["key"])
        if removed:
            unkept.append(removed)
    from kizen_builder.translate import (
        dropped_secret_warnings,
        exit_loop_problems,
        resolve_exit_loop_targets,
    )

    resolve_exit_loop_targets(payload["steps"])
    if problems := exit_loop_problems(payload["steps"], current.get("steps")):
        raise PlanError("invalid automation graph:\n  - " + "\n  - ".join(problems))
    unkept += dropped_secret_warnings(current, payload["steps"])
    return payload, kept, unkept


# Keys a PUT resets to Kizen's default when they're left out or sent as the
# model default (confirmed live 2026-10-30), so an update keeps the live value
# of each one the spec doesn't set.
_KEPT_STEP_KEYS = (
    "description",
    "user_description",
    "should_skip_execution",
    "continue_with_branch",
    "action_on_failure",
    "error_notification_severity_level",
)
_KEPT_TRIGGER_KEYS = ("description", "user_description", "should_skip_execution")


@dataclass(frozen=True)
class _KeptBlockKeys:
    """Config-block keys an update keeps live, all or none: when the spec
    block sets none of ``set_by`` (default: ``keys``) and every ``read`` key
    (default: ``keys``) is non-null live, each of ``keys`` gets ``write`` of
    its live value. A live ``default``, what Kizen stores when a PUT leaves
    the key out, is carried without naming the step in ``keeps_live``.
    ``within`` names a sub-block holding the keys, used only when the block's
    ``type`` names it, live and built; there "set" means present in the
    spec's dict. ``when``, given the built and live blocks, can rule it out."""

    keys: tuple[str, ...]
    read: tuple[str, ...] = ()
    set_by: tuple[str, ...] = ()
    write: Callable[[Any], Any] = lambda v: v
    within: str | None = None
    default: Any = None
    when: Callable[[dict[str, Any], dict[str, Any]], bool] = lambda built, live: True


_KEPT_LLM_PROMPT_KEYS = (
    _KeptBlockKeys(("merge_field_validation",), default="error_if_required"),
    _KeptBlockKeys(("is_advanced",)),
    _KeptBlockKeys(("output_format",)),
)

# A PUT that leaves `secrets` out clears them (confirmed live 2026-12-22).
_KEPT_SECRETS = _KeptBlockKeys(("secrets",), write=lambda v: _secret_names(v))

# Config-block keys a PUT resets the same way, by step type (confirmed live
# 2026-10-30). The exceptions are a stop's action, an update_variable's
# value_resolution and an AI step's output_format, which Kizen keeps when left
# out (confirmed live 2026-10-30, 2026-11-11 and 2026-12-22). They're carried so
# `diff` doesn't report them as removed, and so a stop's two keys go together.
_KEPT_BLOCK_KEYS: dict[str, tuple[_KeptBlockKeys, ...]] = {
    "schedule_activity": (
        _KeptBlockKeys(("target_variable",), write=lambda v: _unwrap_variable_name(v)),
        _KeptBlockKeys(("variable_field_resolution",)),
    ),
    "call_llm": (
        # Kizen rejects a server without an account, so they carry as a pair.
        _KeptBlockKeys(
            ("mcp_server_id", "run_tools_as_id"),
            read=("mcp_server", "run_tools_as"),
            set_by=("mcp_server", "mcp_server_id", "run_tools_as", "run_tools_as_id"),
            write=lambda v: _unwrap_id(v),
        ),
        _KeptBlockKeys(("max_sequential_turns",)),
        _KeptBlockKeys(("tool_failure_policy",)),
        *_KEPT_LLM_PROMPT_KEYS,
    ),
    "file_content_extraction": _KEPT_LLM_PROMPT_KEYS,
    "audio_transcription": _KEPT_LLM_PROMPT_KEYS,
    "condition": (
        _KeptBlockKeys(
            ("merge_field_validation",),
            within="llm_decision",
            default="error_if_required",
        ),
    ),
    # Both go, so nothing rests on what Kizen does with a partial block.
    "stop_execution": (
        _KeptBlockKeys(("action",)),
        _KeptBlockKeys(("notify",), default=False),
    ),
    "code_step": (_KEPT_SECRETS,),
    "plugin_code_step": (
        # First, so the secrets' check sees a kept pin.
        _KeptBlockKeys(("preview_user_id",)),
        replace(_KEPT_SECRETS, when=lambda b, live: runs_same_plugin_step(b, live)),
    ),
    "update_variable": (_KeptBlockKeys(("value_resolution",)),),
    # Read as the loop's id; `resolve_exit_loop_targets` turns it into the key.
    "exit_loop": (_KeptBlockKeys(("step",), set_by=("loop_to_exit", "step")),),
    # The planner always sends the first four, so its defaults would replace
    # a live value: a live unarchive would become overwrite, which deletes
    # the archived record. Kizen keeps the two resolutions when a PUT leaves
    # them out (confirmed live 2026-12-08); they're carried for `diff`.
    "create_related_entity": (
        _KeptBlockKeys(("context_entity_field_resolution",)),
        _KeptBlockKeys(("variable_field_resolution",), default="overwrite"),
        _KeptBlockKeys(
            ("existing_record_found_action",), default="error_do_not_create"
        ),
        _KeptBlockKeys(("archived_record_found_action",), default="overwrite"),
        _KeptBlockKeys(("new_entity_owner_resolution",), default="overwrite"),
        _KeptBlockKeys(("new_entity_stage_resolution",), default="overwrite"),
    ),
    # A PUT that leaves them out resets them (confirmed live 2026-11-25).
    "find_single_record": (
        _KeptBlockKeys(("when_no_records_found",), default="error"),
        _KeptBlockKeys(("when_multiple_records_found",), default="use_first"),
        _KeptBlockKeys(("conflict_resolution",), default="overwrite"),
    ),
    # A PUT that leaves it out resets it (confirmed live 2026-12-08).
    "return_values": (_KeptBlockKeys(("after_return",), default="continue"),),
}


def _kept_values(
    kept: _KeptBlockKeys, set_in_spec: set[str], live_block: dict[str, Any]
) -> dict[str, Any]:
    if set_in_spec & set(kept.set_by or kept.keys):
        return {}
    live_values = [live_block.get(k) for k in kept.read or kept.keys]
    if any(v is None for v in live_values):
        return {}
    return {k: kept.write(v) for k, v in zip(kept.keys, live_values, strict=True)}


def _changes(
    kept: _KeptBlockKeys, built: dict[str, Any], values: dict[str, Any]
) -> bool:
    return any(
        built.get(k) != v and not (k not in built and v == kept.default)
        for k, v in values.items()
    )


def _kept_block(
    spec: AutomationStepDef | AutomationTriggerDef,
    built: dict[str, Any],
    live: dict[str, Any],
) -> tuple[str | None, dict[str, Any], bool]:
    """The step's config-block field, its built block with the live value,
    as written, of each kept block key the spec block leaves out, and
    whether that changed anything Kizen would store."""
    if (
        not isinstance(spec, AutomationStepDef)
        or spec.step_type not in _KEPT_BLOCK_KEYS
    ):
        return None, {}, False
    field = _block_field_for(spec.step_type)
    spec_block = getattr(spec, field)
    set_in_spec = spec_block.model_fields_set if spec_block is not None else set()
    live_block = live.get(field) or {}
    block = dict(built.get(field) or {})
    changed = False
    for kept in _KEPT_BLOCK_KEYS[spec.step_type]:
        if not kept.when(block, live_block):
            continue
        if kept.within is None:
            values = _kept_values(kept, set_in_spec, live_block)
            changed |= _changes(kept, block, values)
            block.update(values)
        elif live_block.get("type") == block.get("type") == kept.within:
            sub = getattr(spec_block, kept.within, None)
            values = _kept_values(
                kept,
                set(sub) if isinstance(sub, dict) else set(),
                live_block.get(kept.within) or {},
            )
            inner = block.get(kept.within) or {}
            changed |= _changes(kept, inner, values)
            if values:
                block[kept.within] = {**inner, **values}
    return field, block, changed


def _kept_trigger_settings(
    spec: AutomationStepDef | AutomationTriggerDef,
    built: dict[str, Any],
    live: dict[str, Any],
    unkept: list[str],
) -> tuple[str | None, dict[str, Any], bool]:
    """`_kept_block` for a field_updated trigger, and for each trigger of a
    goal. Kizen gives a goal's triggers new ids on every PUT, so a goal
    trigger the spec's id doesn't match pairs with the one unmatched live
    trigger of its kind, when the kind is unique on both sides. Never by
    position: an added or reordered trigger would take another's settings.
    A trigger left unpaired that live settings would have reached gets a
    line in ``unkept``."""
    field = trigger_config_field("field_updated")
    if isinstance(spec, AutomationTriggerDef):
        if spec.trigger_type != "field_updated":
            return None, {}, False
        block = _keep_live_match_modes(
            _to_dict(spec.trigger_field_updated),
            built.get(field) or {},
            live.get(field) or {},
        )
        return field, block, block != built.get(field)
    if spec.step_type != "goal" or spec.step_goal is None:
        return None, {}, False
    goal = built.get("step_goal") or {}
    pairs = list(zip(spec.step_goal.triggers, goal.get("triggers") or [], strict=True))
    live_triggers = (live.get("step_goal") or {}).get("triggers") or []
    by_id = {t["id"]: t for t in live_triggers if t.get("id")}
    matched = {t_spec.get("id") for t_spec, _ in pairs} & set(by_id)
    spec_kinds = Counter(
        _goal_trigger_kind(t_built)
        for t_spec, t_built in pairs
        if t_spec.get("id") not in matched
    )
    live_by_kind: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for t in live_triggers:
        if t.get("id") not in matched:
            live_by_kind.setdefault(_goal_trigger_kind(t), []).append(t)
    triggers = []
    for t_spec, t_built in pairs:
        t_live = by_id.get(t_spec.get("id"))
        if t_live is None:
            kind = _goal_trigger_kind(t_built)
            candidates = live_by_kind.get(kind, [])
            if spec_kinds[kind] == 1 and len(candidates) == 1:
                t_live = candidates[0]
            elif any(
                _kept_goal_trigger(t_spec, t_built, c) != t_built for c in candidates
            ):
                unkept.append(
                    f"step '{built['key']}' goal trigger '{t_built['key']}' "
                    f"({t_built['type']}) matches no live trigger by id, and its "
                    "kind isn't unique in the goal, so its live settings aren't "
                    "kept. Give it the live trigger's current id (`automations "
                    "show`), or set them in the spec."
                )
        if t_live is not None:
            t_built = _kept_goal_trigger(t_spec, t_built, t_live)
        triggers.append(t_built)
    block = {**goal, "triggers": triggers}
    return "step_goal", block, block != goal


def _goal_trigger_kind(trigger: dict[str, Any]) -> tuple[Any, ...]:
    """What pairs a goal trigger, built or live, when ids don't: its type,
    and an activity_logged trigger's activity type."""
    trigger_type = trigger.get("trigger_type") or trigger.get("type")
    if trigger_type != "activity_logged":
        return (trigger_type,)
    block = trigger.get(trigger_config_field(trigger_type)) or {}
    return (
        trigger_type,
        _unwrap_id(block.get("activity_type")) or block.get("activity_type_id"),
    )


def _kept_goal_trigger(
    t_spec: dict[str, Any], t_built: dict[str, Any], t_live: dict[str, Any]
) -> dict[str, Any]:
    """A field_updated goal trigger keeps its live match modes, and an
    activity_logged one the live `scheduled_activity_variable` its spec
    block leaves out, which a PUT without it clears."""
    field = trigger_config_field(t_built.get("type") or "")
    if t_built.get("type") == "field_updated":
        return {
            **t_built,
            field: _keep_live_match_modes(
                t_spec.get(field) or {},
                t_built.get(field) or {},
                t_live.get(field) or {},
            ),
        }
    if t_built.get("type") == "activity_logged":
        variable = _unwrap_variable_name(
            (t_live.get(field) or {}).get("scheduled_activity_variable")
        )
        if variable and "scheduled_activity_variable" not in (t_spec.get(field) or {}):
            return {
                **t_built,
                field: {
                    **(t_built.get(field) or {}),
                    "scheduled_activity_variable": variable,
                },
            }
    return t_built


def _kept_return_variable(
    spec: AutomationStepDef | AutomationTriggerDef,
    built: dict[str, Any],
    live: dict[str, Any],
) -> tuple[str | None, dict[str, Any], bool]:
    """`_kept_block` for an initialize_variable: a live `is_return_variable:
    true` the built variable leaves out is kept. Variables are rebuilt on
    every PUT, so a left-out one resets to false (confirmed live 2026-11-25)."""
    if (
        not isinstance(spec, AutomationStepDef)
        or spec.step_type != "initialize_variable"
    ):
        return None, {}, False
    field = _block_field_for(spec.step_type)
    block = built.get(field) or {}
    variable = block.get("variable")
    live_variable = (live.get(field) or {}).get("variable") or {}
    if (
        not isinstance(variable, dict)
        or "is_return_variable" in variable
        or live_variable.get("is_return_variable") is not True
    ):
        return None, {}, False
    return field, {**block, "variable": {**variable, "is_return_variable": True}}, True


def _keep_live_match_modes(
    spec: dict[str, Any], built: dict[str, Any], live: dict[str, Any]
) -> dict[str, Any]:
    out = dict(built)
    for side in ("from", "to"):
        mode = f"{side}_match_mode"
        if (
            spec.get(f"{side}_value") is not None
            and not spec.get(mode)
            and live.get(f"{side}_value") is not None
            and live.get(mode)
        ):
            out[mode] = live[mode]
    return out


def _carry_omitted_step_keys(
    payload: dict[str, Any], auto: AutomationDef, current: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Give each spec step and trigger whose `id` matches a live one the live
    value of every kept key, and kept block key, the spec leaves out. Returns
    the payload, the keys of the steps and triggers whose payload that
    changed, and `_kept_trigger_settings`' unpaired goal triggers.

    Matched by id only: a step without one is new to the server, and pairing
    it by position could stamp one step's settings on another."""
    live_steps = {s["id"]: s for s in current.get("steps") or [] if s.get("id")}
    live_triggers = {t["id"]: t for t in current.get("triggers") or [] if t.get("id")}
    spec_triggers = {t.id: t for t in auto.triggers if t.id}
    kept: list[str] = []
    unkept: list[str] = []

    def carry(
        built: dict[str, Any],
        spec: AutomationStepDef | AutomationTriggerDef | None,
        live: dict[str, Any] | None,
        keys: tuple[str, ...],
    ) -> dict[str, Any]:
        if spec is None or live is None:
            return built
        values = {
            k: live[k]
            for k in keys
            if k not in spec.model_fields_set and live.get(k) is not None
        }
        # The branch a skipped condition or goal runs means nothing without
        # the skip, so it is kept only with a kept skip.
        if values.get("should_skip_execution") is not True:
            values.pop("continue_with_branch", None)
        field, block, block_kept = _kept_block(spec, built, live)
        if field is None:
            field, block, block_kept = _kept_trigger_settings(spec, built, live, unkept)
        if field is None:
            field, block, block_kept = _kept_return_variable(spec, built, live)
        if block_kept or any(built.get(k) != v for k, v in values.items()):
            kept.append(built["key"])
        out = {**built, **values}
        if field is not None and block != (built.get(field) or {}):
            out[field] = block
        return out

    # Triggers can't pair by index: a manual one is prepended when the spec
    # has none. The payload carries `id` only from the spec.
    triggers = [
        carry(
            t,
            spec_triggers.get(t.get("id")),
            live_triggers.get(t.get("id")),
            _KEPT_TRIGGER_KEYS,
        )
        for t in payload["triggers"]
    ]
    steps = [
        carry(built, spec, live_steps.get(spec.id or ""), _KEPT_STEP_KEYS)
        for spec, built in zip(auto.steps, payload["steps"], strict=True)
    ]
    return {**payload, "triggers": triggers, "steps": steps}, kept, unkept


def _merge_server_state(
    payload: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    """Fold live server-managed state into an update payload.

    PUT replaces the whole automation, so fields the spec doesn't model
    (variables, throttles, …) must be carried over from the live
    automation or the API rejects the write / drops them. Spec-provided
    values win over carried-over ones. Also stamps ``last_revision``
    (optimistic concurrency — a concurrent edit between plan and apply
    surfaces as an API error).

    Variable ``id``s are STRIPPED everywhere: the server recreates the
    variable set wholesale on every PUT no matter what (sent ids are not
    preserved), and an ``id`` inside an initialize_variable step's variable
    definition makes the PUT crash with HTTP 500 (observed live on
    update_current_price / daily_trigger / form_submission). Variables are
    matched by name.
    """
    server_fields: dict[str, Any] = {}
    # No folder: a PUT without `folder_id` keeps the live one, and carrying it
    # would undo a move made after the read (`folders/move` doesn't bump the
    # revision, so `last_revision` wouldn't catch it).
    if current.get("variables"):
        # Same read→write reduction as step-level variable definitions
        # (expanded data_subtype → bare UUID, ids stripped).
        server_fields["variables"] = [
            _normalize_variable(v) for v in current["variables"]
        ]
    for field in (
        "priority_rank",
        "repeated_return_behavior",
        "error_notification_severity_level",
        "trigger_throttle_seconds",
        "debug_next_n_executions",
        "concurrency_limit",
        "concurrent_execution_behavior",
    ):
        if current.get(field) is not None:
            server_fields[field] = current[field]
    merged = {**server_fields, **payload}
    if "triggers" in merged:
        merged["triggers"] = _carry_webhook_auth(merged["triggers"], current)
    merged["last_revision"] = current.get("revision")
    return merged


def _keep_rule_descriptions_and_layouts(
    payload: dict[str, Any], current: dict[str, Any]
) -> None:
    """Carry each live filter rule's ``description`` (the editor's card text)
    and ``view_model`` (its layout), which a spec doesn't write, onto the
    outgoing rule in the same place of the same step, when the spec leaves
    the rule as it is. Sent bare, the rule would get Kizen's layout in place
    of the one it has, which may be the UI's."""
    live_steps = {s["id"]: s for s in current.get("steps") or []}
    for step in payload.get("steps") or []:
        live = live_steps.get(step.get("id"))
        if live is None or live.get("step_type") != step["type"]:
            continue
        cfg_field = _block_field_for(step["type"])
        fc = (step.get(cfg_field) or {}).get("filter_config")
        live_fc = (live.get(cfg_field) or {}).get("filter_config")
        if not fc or not live_fc:
            continue
        live_groups = live_fc.get("query") or []
        for group, live_group in zip(fc.get("query") or [], live_groups, strict=False):
            rules = group["filters"] = list(group.get("filters") or [])
            live_rules = live_group.get("filters") or []
            for j, (rule, live_rule) in enumerate(zip(rules, live_rules, strict=False)):
                if _rule_core(rule) != _rule_core(live_rule):
                    continue
                kept = {
                    k: live_rule[k]
                    for k in ("description", "view_model")
                    if k in live_rule and k not in rule
                }
                if kept:
                    rules[j] = {**rule, **kept}


def _rule_core(rule: dict[str, Any]) -> dict[str, Any]:
    # The CLI's and the UI's view_model for the same rule can differ in ids.
    return {k: v for k, v in rule.items() if k not in ("description", "view_model")}


# ---------------------------------------------------------------------------
# Lifecycle: delete / duplicate
# ---------------------------------------------------------------------------


def plan_delete_automation(api_name: str) -> Plan:
    """Plan deletion of one automation."""
    env = load_env_config().name
    existing = next((a for a in list_automations() if a["api_name"] == api_name), None)
    if existing is None:
        raise PlanError(f"no automation with api_name '{api_name}'")
    op = PlanOperation(
        action="delete",
        kind="automation",
        key=api_name,
        preview={
            "env": env,
            "api_name": api_name,
            "name": existing.get("name"),
            "used_by": ref_tools.preview_used_by(
                lambda c: ref_api.automation_references(c, existing["id"]),
                f"kizen automations where-used {shlex.quote(api_name)}",
            ),
        },
        existing_uuid=existing["id"],
    )
    return Plan.build(
        env=env, summary=f"Delete automation '{api_name}'", operations=[op]
    )


def plan_duplicate_automation(api_name: str, *, name: str | None = None) -> Plan:
    """Plan duplication of one automation.

    Confirmed live — see api/automations.py's duplicate_automation docstring
    for the discovered quirk: the server ignores a custom "name" and always
    auto-names the copy "<original> (copy #N)" itself.
    """
    env = load_env_config().name
    existing = next((a for a in list_automations() if a["api_name"] == api_name), None)
    if existing is None:
        raise PlanError(f"no automation with api_name '{api_name}'")
    payload: dict[str, Any] = {}
    if name:
        payload["name"] = name
    op = PlanOperation(
        action="duplicate",
        kind="automation",
        key=f"{api_name}:duplicate",
        preview={
            "env": env,
            "source": api_name,
            "requested_name": name
            or "(none — server auto-names it '<original> (copy #N)')",
        },
        payload=payload,
        existing_uuid=existing["id"],
    )
    return Plan.build(
        env=env, summary=f"Duplicate automation '{api_name}'", operations=[op]
    )


# ---------------------------------------------------------------------------
# Folders (org/navigation) — confirmed live (create/update/delete round
# tripped against a throwaway folder); see api/automations.py's folders
# section for the one wire-format surprise (update is PATCH, not PUT).
# ---------------------------------------------------------------------------


def _live_folders() -> list[dict[str, Any]]:
    from kizen_builder.api import automations as auto_api
    from kizen_builder.api.client import KizenClient

    cfg = load_env_config()
    with KizenClient(cfg) as client:
        return auto_api.list_folders(client)


def _find_folder(identifier: str, folders: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = next((f for f in folders if f.get("id") == identifier), None)
    if by_id is not None:
        return by_id
    matches = [f for f in folders if f.get("name") == identifier]
    if not matches:
        available = [f.get("name") for f in folders]
        raise PlanError(f"folder '{identifier}' not found. Available: {available}")
    if len(matches) > 1:
        ids = ", ".join(str(f.get("id")) for f in matches)
        raise PlanError(
            f"folder '{identifier}' matches {len(matches)} folders; give its UUID: {ids}"
        )
    return matches[0]


def plan_create_folder(name: str, *, parent: str | None = None) -> Plan:
    """Plan creation of one automation folder."""
    env = load_env_config().name
    payload: dict[str, Any] = {"name": name}
    if parent:
        payload["parent_folder_id"] = _find_folder(parent, _live_folders())["id"]
    op = PlanOperation(
        action="create",
        kind="automation_folder",
        key=f"folder:{name}",
        preview={"env": env, "name": name, "parent": parent},
        payload=payload,
    )
    return Plan.build(
        env=env, summary=f"Create automation folder '{name}'", operations=[op]
    )


def plan_update_folder(
    identifier: str, *, name: str | None = None, parent: str | None = None
) -> Plan:
    """Plan an update to one automation folder's name and/or parent."""
    env = load_env_config().name
    folders = _live_folders()
    current = _find_folder(identifier, folders)
    payload: dict[str, Any] = {}
    if name:
        payload["name"] = name
    if parent is not None:
        payload["parent_folder_id"] = (
            _find_folder(parent, folders)["id"] if parent else None
        )
        # Server-side bug (confirmed live 2026-08-04): PATCH
        # .../folders/{id} 500s whenever parent_folder_id is sent without
        # name in the same body, even though PatchedWriteAutomationFolderRequest
        # marks both optional. Echoing the current name alongside a
        # parent-only change routes around it.
        payload.setdefault("name", current["name"])
    if not payload:
        raise PlanError("nothing to update — pass --name and/or --parent")
    op = PlanOperation(
        action="update",
        kind="automation_folder",
        key=f"folder:{current.get('name') or identifier}",
        preview={"env": env, **payload},
        payload=payload,
        existing_uuid=current["id"],
    )
    return Plan.build(
        env=env, summary=f"Update automation folder '{identifier}'", operations=[op]
    )


def plan_delete_folder(identifier: str) -> Plan:
    """Plan deletion of one automation folder."""
    env = load_env_config().name
    current = _find_folder(identifier, _live_folders())
    op = PlanOperation(
        action="delete",
        kind="automation_folder",
        key=f"folder:{current.get('name') or identifier}",
        preview={"env": env, "name": current.get("name")},
        existing_uuid=current["id"],
    )
    return Plan.build(
        env=env, summary=f"Delete automation folder '{identifier}'", operations=[op]
    )


def _automation_preview(
    env: str,
    auto: AutomationDef,
    payload: dict[str, Any],
    ctx: LiveContext,
    checked: CheckedSpec,
    *,
    live_active: bool | None = None,
    current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the `--dry-run` preview cell for one automation.

    ``live_active`` is the current live value, passed by
    ``plan_update_automation`` once ``auto.active`` has been resolved to a
    concrete bool. When the resolved value differs from live, the preview
    names it as a transition (`True → False (DEACTIVATES a live
    automation)`) instead of a bare bool, so a reviewer scanning
    `--dry-run` output sees a change, not a value. ``plan_create_automation``
    has no live state to compare against and omits ``live_active``.
    ``current``, the live automation, tells a value kept live from one the
    planner chose. ``step_keys`` maps each spec step key to the key a read
    gives the step after the write.
    """
    active_display: Any = auto.active
    if live_active is not None and live_active != auto.active:
        direction = (
            "DEACTIVATES a live automation"
            if auto.active is False
            else "ACTIVATES an inactive automation"
        )
        active_display = f"{live_active} → {auto.active} ({direction})"
    from kizen_builder.translate import exit_loop_dead_end_warnings

    warnings = [
        *(_warning_line(f) for f in checked.warnings),
        *_unlaid_rule_warnings(payload),
        *exit_loop_dead_end_warnings(payload["steps"]),
        *plugin_binding_warnings(payload["steps"], ctx),
    ]
    if any(s["type"] == "call_automation" for s in payload["steps"]):
        warnings += inactive_start_targets(payload["steps"], ctx.automations())
    defaults = [*checked.defaults, *_planned_defaults(auto, payload, current)]
    from kizen_builder.translate import planned_step_keys

    return {
        "env": env,
        "api_name": auto.api_name,
        "name": auto.name,
        "type": auto.type,
        "target_object": auto.target_object,
        "active": active_display,
        "trigger_count": len(auto.triggers),
        "step_count": len(auto.steps),
        **({"defaults": defaults} if defaults else {}),
        **({"warnings": warnings} if warnings else {}),
        "step_keys": planned_step_keys(payload["steps"]),
    }


def _planned_defaults(
    auto: AutomationDef, payload: dict[str, Any], current: dict[str, Any] | None
) -> list[str]:
    """A `defaults` line for each match mode, context_entity_field
    resolution and plugin step's secrets the planner chose: the spec leaves
    it out, and the live trigger or step doesn't supply it."""
    live = current or {}
    live_triggers = {t["id"]: t for t in live.get("triggers") or [] if t.get("id")}
    live_steps = {s["id"]: s for s in live.get("steps") or [] if s.get("id")}
    field = trigger_config_field("field_updated")
    lines: list[str] = []
    for t, built in zip(triggers_with_manual(auto), payload["triggers"], strict=True):
        if t.trigger_type == "field_updated":
            lines += _match_mode_defaults(
                f"trigger '{built['key']}'",
                _to_dict(t.trigger_field_updated),
                built[field],
                (live_triggers.get(t.id or "") or {}).get(field) or {},
            )
    for step, built in zip(auto.steps, payload["steps"], strict=True):
        if step.step_type in ("create_related_entity", "goal", "plugin_code_step"):
            cfg = _block_field_for(step.step_type)
            block = getattr(step, cfg)
            spec = _to_dict(block)
            if step.step_type == "plugin_code_step" and not _sets_secrets(block):
                spec.pop("secrets", None)
            lines += step_planned_defaults(
                step.key,
                step.step_type,
                spec,
                built.get(cfg) or {},
                (live_steps.get(step.id or "") or {}).get(cfg) or {},
            )
    k = "repeated_return_behavior"
    if k in payload and auto.repeated_return_behavior is None and not live.get(k):
        lines.append(f"{k}: '{payload[k]}' (there is a return_values step)")
    return lines


def step_planned_defaults(
    key: str,
    step_type: str,
    spec: dict[str, Any],
    built: dict[str, Any],
    live: dict[str, Any] | None = None,
) -> list[str]:
    """`_planned_defaults` for one step's config block."""
    live = live or {}
    if step_type == "create_related_entity":
        k = "context_entity_field_resolution"
        if built.get("context_entity_field") and not spec.get(k) and not live.get(k):
            many = "is" if built[k] == "add_only" else "isn't"
            return [
                f"step '{key}' {k}: '{built[k]}' (context_entity_field {many} to-many)"
            ]
        return []
    if step_type == "plugin_code_step":
        if (
            "secrets" in spec
            or runs_same_plugin_step(built, live)
            or not built.get("secrets")
        ):
            return []
        names = ", ".join(f"'{s['name']}'" for s in built["secrets"])
        return [f"step '{key}' secrets: {names} (its app declares them)"]
    if step_type != "goal":
        return []
    field = trigger_config_field("field_updated")
    live_triggers = {t["id"]: t for t in live.get("triggers") or [] if t.get("id")}
    lines: list[str] = []
    nested = zip(spec.get("triggers") or [], built.get("triggers") or [], strict=True)
    for t_spec, t_built in nested:
        if t_built["type"] == "field_updated":
            lines += _match_mode_defaults(
                f"step '{key}' goal trigger '{t_built['key']}'",
                t_spec.get(field) or {},
                t_built[field],
                (live_triggers.get(t_spec.get("id")) or {}).get(field) or {},
            )
    return lines


def _match_mode_defaults(
    where: str, spec: dict[str, Any], built: dict[str, Any], live: dict[str, Any]
) -> list[str]:
    lines = []
    for side in ("from", "to"):
        mode = f"{side}_match_mode"
        kept = live.get(f"{side}_value") is not None and live.get(mode)
        if built.get(mode) and not spec.get(mode) and not kept:
            lines.append(f"{where} {mode}: '{built[mode]}' ({side}_value is set)")
    return lines


def _warning_line(f: Finding) -> str:
    return f"{f.text()} (see: {f.hint})" if f.hint else f.text()


def _folder_preview(
    auto: AutomationDef, ctx: LiveContext, current: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The preview's `folder` cell: the spec's folder on create, and on update
    the live one, as `<old> → <new>` when the spec moves it."""
    live = (current or {}).get("folder") or {}
    target = ctx.folder(auto.folder) if auto.folder else live
    if not target:
        return {}
    if live and live.get("id") != target.get("id"):
        return {"folder": " → ".join(folder_labels(live, target))}
    return {"folder": target.get("name")}


def folder_labels(before: dict[str, Any], after: dict[str, Any]) -> tuple[str, str]:
    """Two folders by name, with a short id on each when two folders share
    the name (the server allows it)."""
    same_name = before.get("name") == after.get("name")
    twins = same_name and before.get("id") != after.get("id")

    def label(f: dict[str, Any]) -> str:
        name = str(f.get("name"))
        return f"{name} ({str(f.get('id'))[:8]})" if twins else name

    return label(before), label(after)


# A group's closer is a child of its initiator, not a parallel lane.
_CLOSER_STEP_TYPES = frozenset({"merge_branches", "next_or_finish"})


def _fan_out_warnings(auto: AutomationDef) -> list[str]:
    """Parallel lanes belong under a `branch` step. A plain fan-out still
    saves, but Kizen's 2026-09-28 migration put a `branch` step in front of
    every one, and an update from a spec without it removes it again."""
    lanes = Counter(
        s.parent_key
        for s in auto.steps
        if s.parent_key
        and s.parent_branch is None
        and s.step_type not in _CLOSER_STEP_TYPES
    )
    types = {s.key: s.step_type for s in auto.steps}
    return [
        f"step '{key}' has {n} parallel children but is a '{types[key]}', not a "
        "'branch'; put a 'branch' step in front of the fan-out"
        for key, n in lanes.items()
        if n > 1 and types[key] != "branch"
    ]


def _unlaid_rule_warnings(payload: dict[str, Any]) -> list[str]:
    """One line per raw rule comparing a variable, or a record variable's
    field, to a record variable's field with no ``view_model``. Kizen writes
    none for the first and a wrong one for the second, and the editor then
    shows the step wrong (2026-12-08)."""
    warnings = []
    for step in payload.get("steps") or []:
        if step["type"] not in ("condition", "search_records", "find_single_record"):
            continue
        fc = (step.get(_block_field_for(step["type"])) or {}).get("filter_config")
        for group in (fc or {}).get("query") or []:
            for rule in group.get("filters") or []:
                if (
                    rule.get("type") != "variable"
                    or rule.get("value_type") != "entity_variable_field"
                    or "view_model" in rule
                ):
                    continue
                if rule.get("subtype") == "entity_variable_field":
                    warnings.append(
                        f"step '{step['key']}': the rule on record variable "
                        f"'{rule.get('entity_variable_name')}' compares to "
                        "another record variable's field without the Kizen "
                        "editor's layout. Kizen lays it out as a static value, "
                        "so the editor shows it wrong. It still runs."
                    )
                else:
                    warnings.append(
                        f"step '{step['key']}': the rule on variable "
                        f"'{rule.get('lhs_variable_name')}' compares to a record "
                        "variable field and has no view_model. Kizen writes no "
                        "layout for it, so the editor shows nothing of the step. "
                        "It still runs."
                    )
    return warnings


# ---------------------------------------------------------------------------
# Top-level payload builder
# ---------------------------------------------------------------------------


def _build_automation_payload(
    auto: AutomationDef, ctx: LiveContext, warnings: list[Finding] | None = None
) -> dict[str, Any]:
    """The wire payload. Every graph problem `validate_payload` finds is
    raised at once, with ``warnings`` riding along."""
    payload: dict[str, Any] = {
        "name": auto.name,
        "api_name": auto.api_name,
        "type": auto.type,
        "active": auto.active,
        "skip_non_working_days": auto.skip_non_working_days,
        "return_all_steps_errors": True,
    }
    if auto.target_object:
        payload["custom_object_id"] = ctx.object_uuid(auto.target_object)
    if auto.folder:
        payload["folder_id"] = ctx.folder_uuid(auto.folder)
    if auto.user_description:
        payload["user_description"] = auto.user_description
    if auto.error_notification_email is not None:
        payload["error_notification_email"] = auto.error_notification_email
    if auto.priority_rank is not None:
        payload["priority_rank"] = auto.priority_rank
    for key in (
        "trigger_throttle_seconds",
        "concurrency_limit",
        "concurrent_execution_behavior",
    ):
        if (value := getattr(auto, key)) is not None:
            payload[key] = value
    if auto.repeated_return_behavior is not None:
        payload["repeated_return_behavior"] = auto.repeated_return_behavior

    triggers = triggers_with_manual(auto)
    payload["triggers"] = [_build_trigger_payload(t, auto, ctx) for t in triggers]
    added = len(triggers) - len(auto.triggers)
    findings = [
        f
        for i, built in enumerate(payload["triggers"][added:])
        if (
            f := _date_field_finding(
                built.get("trigger_on_or_around_date"),
                auto,
                ctx,
                path=f"triggers[{i}].trigger_on_or_around_date",
                fix="on_day with time and period",
            )
        )
    ]
    try:
        payload["steps"] = _build_step_payloads(auto, ctx, warnings)
    except SpecProblems as e:
        raise SpecProblems(findings + e.errors, e.warnings) from e
    except PlanError as e:
        if findings:
            raise SpecProblems([*findings, Finding(str(e))], warnings) from e
        raise

    from kizen_builder.translate import resolve_exit_loop_targets, validate_payload

    resolve_exit_loop_targets(payload["steps"])
    findings += [
        Finding(p, path="triggers" if p.startswith("trigger") else "steps")
        for p in dict.fromkeys(validate_payload(payload))
    ]
    if findings:
        raise SpecProblems(findings, warnings)
    return payload


def triggers_with_manual(auto: AutomationDef) -> list[AutomationTriggerDef]:
    """The spec's triggers as they are sent: every automation carries a
    `manual` trigger, so one is put first when the spec has none, and the
    others renumber after it."""
    triggers = list(auto.triggers)
    if any(t.trigger_type == "manual" for t in triggers):
        return triggers
    manual = AutomationTriggerDef(trigger_type="manual", order=0)
    return [manual] + [
        t.model_copy(update={"order": i + 1}) for i, t in enumerate(triggers)
    ]


# ---------------------------------------------------------------------------
# Helpers — apply common transformations
# ---------------------------------------------------------------------------

# Fields the server returns but rejects on write (read-only / metadata).
_READ_ONLY_KEYS = {"stats", "has_error", "step_error", "deleted"}

# When stripping nested action items (e.g. inside change_field_value.actions[]),
# also drop the per-item `id` since the server assigns those.
_READ_ONLY_KEYS_ON_ACTION_ITEMS = _READ_ONLY_KEYS | {"id"}


def _strip(d: Any, drop: set[str] = _READ_ONLY_KEYS) -> Any:
    """Recursively drop server-only keys from a value tree."""
    if isinstance(d, dict):
        return {k: _strip(v, drop) for k, v in d.items() if k not in drop}
    if isinstance(d, list):
        return [_strip(x, drop) for x in d]
    return d


def _unwrap_id(value: Any) -> str | None:
    """If ``value`` is a dict with ``id``, return the id; if a string, pass through."""
    if isinstance(value, dict):
        return value.get("id")
    if isinstance(value, str):
        return value
    return None


def _unwrap_variable_name(value: Any) -> str | None:
    """Automation-variable references are matched by name, not id. A live
    GET expands them to the full variable definition dict; writes take the
    bare name string (same convention as _normalize_variable_sources)."""
    if isinstance(value, dict):
        return value.get("name")
    if isinstance(value, str):
        return value
    return None


def _split_field_ref(ref: str, auto: AutomationDef) -> tuple[str, str]:
    """Split an 'object.field' reference into (object, field).

    A bare ``ref`` (no dot) is interpreted against the automation's
    ``target_object``.
    """
    if "." in ref:
        obj_api, fld_api = ref.split(".", 1)
        return obj_api, fld_api
    if not auto.target_object:
        raise PlanError(
            f"field_ref '{ref}' is unqualified and the automation has no "
            "target_object to default to."
        )
    return auto.target_object, ref


def _resolve_field_ref(ref: str, auto: AutomationDef, ctx: LiveContext) -> str:
    """Resolve a 'object.field' (or bare) reference to a field UUID."""
    return ctx.field_uuid(*_split_field_ref(ref, auto))


def _resolve_field(value: Any, auto: AutomationDef, ctx: LiveContext) -> str | None:
    """Generic field resolver: handles dict {id}, dict {api_name} hint, or string.

    Returns a bare UUID. Used for fields like ``field_to_modify`` and the
    nested ``field`` blocks inside code_step inputs/outputs.
    """
    if value is None:
        return None
    if isinstance(value, str):
        # Either already a UUID, or an "object.field" ref.
        if is_uuid(value):
            return value
        return _resolve_field_ref(value, auto, ctx)
    if isinstance(value, dict):
        if value.get("id"):
            return value["id"]
        # If only a field api_name is provided, try to resolve via target_object.
        api_name = value.get("name") or value.get("api_name")
        if api_name and auto.target_object:
            return ctx.field_uuid(auto.target_object, api_name)
    return None


def _resolve_activity_type(value: Any, ctx: LiveContext) -> str | None:
    """An activity type reference as a UUID: a UUID, an api_name, or a
    dict with ``id`` (a live read) or ``api_name``."""
    if isinstance(value, dict):
        value = value.get("id") or value.get("api_name")
    if not isinstance(value, str) or not value:
        return None
    return value if is_uuid(value) else ctx.activity_type_uuid(value)


def _resolve_object(value: Any, ctx: LiveContext) -> str | None:
    """Resolve an object reference to a UUID (handles dict, api_name, or UUID)."""
    if value is None:
        return None
    if isinstance(value, str):
        if is_uuid(value):
            return value
        # api_name
        return ctx.object_uuid(value)
    if isinstance(value, dict):
        if value.get("id"):
            return value["id"]
        api_name = value.get("name") or value.get("api_name")
        if api_name:
            return ctx.object_uuid(api_name)
    return None


# ---------------------------------------------------------------------------
# Honoured keys — what each builder reads from its spec block
# ---------------------------------------------------------------------------

_Builder = Callable[..., dict[str, Any]]


def honours(
    *keys: str, unsent_on_read: tuple[str, ...] = ()
) -> Callable[[_Builder], _Builder]:
    """Declare the config-block keys a step/trigger builder reads.

    Any other key in a spec block is a plan-time error: the builder would
    drop it and the step would apply without it. Declared here, next to the
    builder, so the list moves with the code it describes;
    ``tests/test_automation_payloads.py`` checks it against the builder's
    real ``block.get(...)`` calls.

    ``unsent_on_read`` names keys a live read carries that must not be sent
    back (derived linkage, read-side mirrors, and settings the CLI doesn't
    model that Kizen keeps when a PUT leaves them out), so `translate` lets
    them through rather than refusing the read.
    """

    def mark(builder: _Builder) -> _Builder:
        builder.honoured_keys = frozenset(keys)  # type: ignore[attr-defined]
        builder.unsent_on_read = frozenset(unsent_on_read)  # type: ignore[attr-defined]
        return builder

    return mark


def honours_all(builder: _Builder) -> _Builder:
    """Declare that a builder forwards the block to the server rather than
    picking named keys, so there is nothing to reject. Some still drop a
    class of value: `send_related_contact_text` forwards only extra keys
    whose values are scalars, and drops dict or list values."""
    builder.honoured_keys = None  # type: ignore[attr-defined]
    return builder


def _unclassified_read_keys(
    builder: _Builder, block: dict[str, Any], *, skip_empty: bool
) -> set[str]:
    """Keys of a live-read block that the builder neither reads nor declares
    unsent and that aren't read-only. ``skip_empty`` ignores keys whose value
    has nothing to lose; the completeness tests pass False to catch a key
    while it is still null."""
    honoured: frozenset[str] | None = builder.honoured_keys  # type: ignore[attr-defined]
    if honoured is None:
        return set()
    unsent: frozenset[str] = builder.unsent_on_read  # type: ignore[attr-defined]
    unknown = set(block) - honoured - _READ_ONLY_KEYS - unsent
    if skip_empty:
        unknown = {k for k in unknown if block[k] not in (None, [], {}, "")}
    return unknown


def _reject_unhonoured_keys(
    builder: _Builder, block: dict[str, Any], where: str, *, live: bool = False
) -> None:
    """Refuse a block key the builder would drop. ``live`` checks a GET
    block instead of a spec one (see `_unclassified_read_keys`)."""
    honoured: frozenset[str] | None = builder.honoured_keys  # type: ignore[attr-defined]
    if honoured is None:
        return
    if live:
        unknown = _unclassified_read_keys(builder, block, skip_empty=True)
    else:
        unknown = set(block) - honoured
    if not unknown:
        return
    keys = ", ".join(sorted(unknown))
    one = len(unknown) == 1
    if live:
        raise PlanError(
            f"{where}: {keys} would be lost on PUT — the CLI doesn't model "
            f"{'that setting' if one else 'those settings'}, so it stopped "
            "before writing anything. Change this step in the Kizen UI until "
            "the CLI supports it."
        )
    raise PlanError(
        f"{where}: {keys} would be silently dropped — the "
        f"planner doesn't read {'that key' if one else 'those keys'}. "
        f"Keys it reads: {', '.join(sorted(honoured)) or '(none)'}"
    )


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


def _trigger_spec_key(t: AutomationTriggerDef) -> str:
    key = getattr(t, "key", None)
    if key:
        return key
    order = t.order if t.order is not None else 0
    return f"trigger.{t.trigger_type}.{order}"


# Their builders resolve only 'object.field', so a bare name is qualified with
# target_object before dispatch.
_FIELD_REF_TRIGGERS = frozenset({"field_updated", "on_or_around_date"})


def _qualify_trigger_field_ref(
    trigger_type: str, block: dict[str, Any], auto: AutomationDef
) -> dict[str, Any]:
    ref = block.get("field_ref")
    if trigger_type not in _FIELD_REF_TRIGGERS or not isinstance(ref, str) or not ref:
        return block
    if is_uuid(ref):
        rest = {k: v for k, v in block.items() if k != "field_ref"}
        return {**rest, "field_id": block.get("field_id") or ref}
    return {**block, "field_ref": ".".join(_split_field_ref(ref, auto))}


def _resolve_trigger_option_labels(
    trigger_type: str, block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """A `field_updated` block with option names in `from_value`/`to_value`
    resolved to option UUIDs, as `change_field_value` resolves them. An
    unknown name lists the field's options. Other trigger types pass
    through."""
    if trigger_type != "field_updated":
        return block
    field = block.get("field_ref") or block.get("field_id") or block.get("field")
    out = dict(block)
    for k in ("from_value", "to_value"):
        if out.get(k) is not None:
            out[k] = _option_labels_to_ids(field, out[k], auto.target_object, auto, ctx)
    return out


# The server's default and the UI's text. A description in either form names
# no user intent, only (possibly old) stages, so it is rewritten from the
# stages being sent: a spec copied from a read would otherwise label a changed
# trigger with its previous stages.
_GENERATED_STAGE_DESCRIPTION = re.compile(
    r"Stage Updated|Stage Update from '.*' to '.*'", re.DOTALL
)


def _resolve_trigger_stages(
    trigger_type: str,
    key: str,
    block: dict[str, Any],
    description: str | None,
    auto: AutomationDef,
    ctx: LiveContext,
) -> tuple[dict[str, Any], str | None]:
    """A `stage_updated` block with its stage names resolved to UUIDs, and its
    description: the UI's text unless the spec wrote its own. Other trigger
    types pass through.

    Kizen refuses a name, and answers a stage of another pipeline with a
    message that doesn't name the stage (confirmed live 2026-10-30).
    """
    if trigger_type != "stage_updated":
        return block, description
    where = f"trigger '{key}'"
    if not auto.target_object:
        raise PlanError(
            f"{where}: stage_updated needs a pipeline object, and the "
            "automation has no target_object."
        )
    obj = ctx.object_data(auto.target_object)
    if obj.get("object_type") != "pipeline":
        raise PlanError(
            f"{where}: stage_updated needs a pipeline object, and "
            f"'{auto.target_object}' isn't one."
        )
    stages = obj.get("stages") or []
    out = dict(block)
    names = {}
    for k in ("from_stage", "to_stage"):
        value = block.get(k)
        if value is None:
            names[k] = "Any Stage"
            continue
        match = match_option(stages, value)
        if match is None:
            raise PlanError(
                f"{where}: stage '{value}' isn't a stage of "
                f"'{obj.get('display_name') or auto.target_object}'. "
                f"Stages: {', '.join(str(s.get('name')) for s in stages)}"
            )
        out[k] = match["id"]
        names[k] = match["name"]
    if description and not _GENERATED_STAGE_DESCRIPTION.fullmatch(description):
        return out, description
    return out, f"Stage Update from '{names['from_stage']}' to '{names['to_stage']}'"


def _goal_trigger_key(t: dict[str, Any], i: int) -> str:
    return t.get("key") or f"goal_trigger_{i}"


def _reject_unhonoured_goal_trigger_keys(
    step_type: str, block: dict[str, Any], where: str, *, live: bool = False
) -> None:
    """`_reject_unhonoured_keys` for each wait-until trigger of a goal block.
    `_step_goal` forwards the goal's own keys, but builds its triggers with
    the trigger builders, which drop what they don't read."""
    if step_type != "goal":
        return
    for i, t in enumerate(block.get("triggers") or []):
        trigger_type = t.get("trigger_type") or t.get("type")
        builder = _TRIGGER_BUILDERS.get(trigger_type)
        if builder is None:
            continue
        cfg_field = trigger_config_field(trigger_type)
        _reject_unhonoured_keys(
            builder,
            dict(t.get(cfg_field) or {}),
            f"{where} goal trigger '{_goal_trigger_key(t, i)}' {cfg_field}",
            live=live,
        )


def _resolve_goal_trigger_stages(
    step_type: str, block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """A goal block whose `stage_updated` wait-until triggers have stage UUIDs
    and a description. Runs before the goal builder, which translate also
    calls, so the builder never needs a lookup."""
    if step_type != "goal" or not block.get("triggers"):
        return block
    triggers = []
    for i, t in enumerate(block["triggers"]):
        trigger_type = t.get("trigger_type") or t.get("type")
        if trigger_type != "stage_updated":
            triggers.append(t)
            continue
        cfg_field = trigger_config_field(trigger_type)
        resolved, description = _resolve_trigger_stages(
            trigger_type,
            _goal_trigger_key(t, i),
            dict(t.get(cfg_field) or {}),
            t.get("description"),
            auto,
            ctx,
        )
        triggers.append({**t, cfg_field: resolved, "description": description})
    return {**block, "triggers": triggers}


def _build_trigger_payload(
    t: AutomationTriggerDef, auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    p: dict[str, Any] = {
        "key": _trigger_spec_key(t),
        "type": t.trigger_type,
        "prefix": "trigger",
        "user_description": t.user_description,
        "should_skip_execution": t.should_skip_execution,
        "order": t.order if t.order is not None else 0,
    }
    if t.id:
        p["id"] = t.id
    if t.description:
        p["description"] = t.description
    if t.skip_non_working_days is not None:
        p["skip_non_working_days"] = t.skip_non_working_days

    builder = _TRIGGER_BUILDERS.get(t.trigger_type)
    if builder is None:
        raise PlanError(
            f"trigger type '{t.trigger_type}' not yet supported. "
            f"Supported: {sorted(_TRIGGER_BUILDERS)}"
        )
    cfg_field = trigger_config_field(t.trigger_type)
    spec_block = getattr(t, cfg_field, None)
    block_dict: dict[str, Any] = _to_dict(spec_block)
    _reject_unhonoured_keys(builder, block_dict, f"trigger '{p['key']}' {cfg_field}")
    if block_dict.get("scheduled_activity_variable") is not None:
        raise PlanError(
            f"trigger '{p['key']}' {cfg_field}: scheduled_activity_variable "
            "works only on an Activity Logged trigger inside a goal step "
            "(step_goal.triggers); Kizen refuses it on an automation's trigger."
        )
    block_dict = _qualify_trigger_field_ref(t.trigger_type, block_dict, auto)
    try:
        block_dict = _resolve_trigger_option_labels(
            t.trigger_type, block_dict, auto, ctx
        )
    except PlanError as e:
        raise PlanError(f"trigger '{p['key']}': {e}") from e
    block_dict, description = _resolve_trigger_stages(
        t.trigger_type, p["key"], block_dict, p.get("description"), auto, ctx
    )
    if description:
        p["description"] = description
    try:
        p[cfg_field] = builder(block_dict, ctx)
    except PlanError as e:
        raise PlanError(f"trigger '{p['key']}': {e}") from e
    problem = _inbox_selection_problem([p])
    if problem:
        raise PlanError(problem)
    return p


@honours()
def _trigger_manual(_block: dict[str, Any], _ctx: LiveContext) -> dict[str, Any]:
    return {}


@honours("action")
def _trigger_new_entity_created(
    block: dict[str, Any], _ctx: LiveContext
) -> dict[str, Any]:
    return {"action": block.get("action", "create_only")}


@honours("activity_type", "activity_type_id", "scheduled_activity_variable")
def _trigger_activity_logged(block: dict[str, Any], ctx: LiveContext) -> dict[str, Any]:
    activity_id = _resolve_activity_type(
        block.get("activity_type") or block.get("activity_type_id"), ctx
    )
    out: dict[str, Any] = {}
    if activity_id:
        out["activity_type_id"] = activity_id
    # Goals only (`_build_trigger_payload` refuses it on an automation's own
    # trigger), and by name: the variable's id is a 400 (confirmed live
    # 2026-11-25).
    variable = _unwrap_variable_name(block.get("scheduled_activity_variable"))
    if variable:
        out["scheduled_activity_variable"] = variable
    return out


@honours_all
def _trigger_on_or_around_date(
    block: dict[str, Any], ctx: LiveContext
) -> dict[str, Any]:
    # Wire key is field_id (bare UUID); reads return an expanded `field` object.
    field_ref = block.get("field_ref")
    field_id = _unwrap_id(block.get("field")) or block.get("field_id")
    if not field_id and field_ref and "." in field_ref:
        obj_api, fld_api = field_ref.split(".", 1)
        field_id = ctx.field_uuid(obj_api, fld_api)
    out: dict[str, Any] = {
        k: v
        for k, v in block.items()
        if k not in {"field", "field_id", "field_ref"} and v is not None
    }
    if field_id:
        out["field_id"] = field_id
    # Live API only accepts lowercase "am"/"pm" despite the model allowing
    # uppercase for author convenience.
    if out.get("period"):
        out["period"] = out["period"].lower()
    return _strip(out)


@honours_all
def _trigger_webhook(block: dict[str, Any], ctx: LiveContext) -> dict[str, Any]:
    # Drop server-assigned id; pass through the rest as-is.
    return _webhook_auth(_strip(block, drop={"id"}), ctx)


_WEBHOOK_AUTH_KEYS = ("auth_type", "headers", "secret")


def _webhook_auth(block: dict[str, Any], ctx: LiveContext | None) -> dict[str, Any]:
    """Reduce a webhook block's auth to the shape the UI writes (confirmed
    live 2026-10-27). Reads carry `headers: []`, `secret: null`, an expanded
    `secret` and, on older captures, the retired `auth_header_*` keys. A
    header's `html_value` is the UI's rich-text mirror, whose merge-field
    label for a secret is the secret's description. With live lookups it
    follows `value` as a step text's HTML does (`_text_html`); `translate`
    (no lookups) and a carried live auth keep a present one as is."""
    out = {k: v for k, v in block.items() if k not in RETIRED_WEBHOOK_AUTH_KEYS}
    if out.get("secret") is None:
        out.pop("secret", None)
    else:
        out["secret"] = {"api_name": out["secret"].get("api_name")}
    if not out.get("headers"):
        out.pop("headers", None)
    else:
        out["headers"] = [
            h
            if "html_value" in h and not isinstance(ctx, LiveContext)
            else {**h, "html_value": _webhook_header_html(h, ctx)}
            for h in out["headers"]
        ]
    return out


def _webhook_header_html(header: dict[str, Any], ctx: Any) -> Any:
    try:
        return _text_html(header["value"], header.get("html_value"), ctx)
    except PlanError:
        # Before 2026-11-25 a header looked up only its secret's label, so
        # another namespace that isn't an object, or translate's no-lookup
        # context, still gets the fallback label rather than failing.
        def secret_label(namespace: str, field_path: str) -> str | None:
            if namespace == "integration_secret":
                return ctx.integration_secret_description(field_path)
            return None

        return merge_fields.render_html(header["value"], resolve_label=secret_label)


def _carry_webhook_auth(
    triggers: list[dict[str, Any]], current: dict[str, Any]
) -> list[dict[str, Any]]:
    """A spec webhook block without `auth_type` keeps the live trigger's auth:
    a PUT without it resets the trigger to Kizen API auth and changes its
    URL. Matched by trigger id, else by webhook name."""
    live = [t for t in current.get("triggers") or [] if t.get("trigger_webhook")]
    by_id = {t["id"]: t["trigger_webhook"] for t in live if t.get("id")}
    by_name = {t["trigger_webhook"].get("name"): t["trigger_webhook"] for t in live}
    out = []
    for t in triggers:
        block = t.get("trigger_webhook")
        if t.get("type") != "webhook" or block is None or "auth_type" in block:
            out.append(t)
            continue
        match = by_id.get(t.get("id")) or by_name.get(block.get("name"))
        if match is None:
            out.append(t)
            continue
        auth = _webhook_auth(match, None)
        carried = {k: auth[k] for k in _WEBHOOK_AUTH_KEYS if k in auth}
        out.append({**t, "trigger_webhook": {**block, **carried}})
    return out


@honours_all
def _trigger_field_updated(block: dict[str, Any], ctx: LiveContext) -> dict[str, Any]:
    ref = block.get("field_ref", "")
    out: dict[str, Any] = _strip(block, drop={"field_ref"})
    # Reads return an expanded `field` object; the wire key is field_id.
    field = out.pop("field", None)
    if field is not None and not out.get("field_id"):
        out["field_id"] = _unwrap_id(field)
    if ref and "." in ref and not out.get("field_id"):
        obj_api, fld_api = ref.split(".", 1)
        out["field_id"] = ctx.field_uuid(obj_api, fld_api)
    # specific_value matches read from_value/to_value as expanded entity
    # refs ({id, name, …}); the wire takes the bare UUID — the server
    # SILENTLY stores None for the dict form (observed live), so this
    # unwrap is load-bearing. Structured values without an id (e.g.
    # date_between's {date_start, date_end}) pass through unchanged.
    for k in ("from_value", "to_value"):
        v = out.get(k)
        if isinstance(v, dict) and v.get("id"):
            out[k] = v["id"]
    # Kizen stores any_including_blank for a mode left out, so a value
    # without one fired on every change (confirmed live 2026-11-16). A date
    # range gets date_between, as the UI stores it; Kizen also accepts
    # specific_value for one (probed 2026-11-17).
    for side in ("from", "to"):
        value = out.get(f"{side}_value")
        if value is not None and not out.get(f"{side}_match_mode"):
            is_range = isinstance(value, dict) and value.get("type") == "date_range"
            out[f"{side}_match_mode"] = "date_between" if is_range else "specific_value"
    return out


@honours_all
def _trigger_form_submitted(block: dict[str, Any], ctx: LiveContext) -> dict[str, Any]:
    # Writes a bare `form_id`; reads come back as `{form: {id, name, deleted}}`
    # (fixtures/automations/form_and_survey_triggers.raw.json, captured on a
    # custom object 2026-11-02). Kizen 400s a form that isn't on the
    # automation's object with "Form with ID '…' does not exist."
    form_id = _unwrap_id(block.get("form")) or block.get("form_id")
    if not form_id and block.get("form_name"):
        form_id = ctx.form_uuid(block["form_name"])
    out = {
        k: v
        for k, v in block.items()
        if k not in {"form", "form_id", "form_name"} and v is not None
    }
    if form_id:
        out["form_id"] = form_id
    return _strip(out)


@honours_all
def _trigger_survey_submitted(
    block: dict[str, Any], ctx: LiveContext
) -> dict[str, Any]:
    # Same shapes as _trigger_form_submitted, with `survey_id` / `survey`.
    survey_id = _unwrap_id(block.get("survey")) or block.get("survey_id")
    if not survey_id and block.get("survey_name"):
        survey_id = ctx.survey_uuid(block["survey_name"])
    out = {
        k: v
        for k, v in block.items()
        if k not in {"survey", "survey_id", "survey_name"} and v is not None
    }
    if survey_id:
        out["survey_id"] = survey_id
    return _strip(out)


@honours_all
def _trigger_schedule(block: dict[str, Any], _ctx: LiveContext) -> dict[str, Any]:
    # Wire shape is flat and matches the read shape exactly: {rrule,
    # is_advanced}. Confirmed live (2026-07-22) on a global
    # automation's recurring trigger — no id/expansion to unwrap.
    return _strip(block)


@honours_all
def _trigger_scheduled_activity_overdue(
    block: dict[str, Any], ctx: LiveContext
) -> dict[str, Any]:
    # Reads expand `activity` to {id, name, deleted}; write wants an {id}
    # association. Null keys (skip_non_working_days) are dropped.
    out = {k: v for k, v in _strip(block).items() if k != "activity" and v is not None}
    activity_id = _resolve_activity_type(block.get("activity"), ctx)
    if activity_id:
        out["activity"] = {"id": activity_id}
    return out


@honours("from_stage", "to_stage", "fire_on_create")
def _trigger_stage_updated(block: dict[str, Any], _ctx: LiveContext) -> dict[str, Any]:
    # Stage names were resolved before dispatch (_resolve_trigger_stages).
    # Both stage keys are required, null meaning Any Stage; Kizen accepts and
    # ignores `stage_field`, so it's never sent (confirmed live 2026-10-30).
    return {
        "from_stage": block.get("from_stage"),
        "to_stage": block.get("to_stage"),
        "fire_on_create": bool(block.get("fire_on_create", False)),
    }


@honours("receiving_inbox", "selected_integrated_inboxes")
def _trigger_email_received(block: dict[str, Any], _ctx: LiveContext) -> dict[str, Any]:
    # Contact automations only: a custom object gets 400 "only client custom
    # object is allowed" (confirmed live 2026-10-14). Reads expand each
    # selected inbox to {id, email}; the wire takes bare UUIDs. An empty
    # selection passes through; only specs reject it (_inbox_selection_problem).
    receiving_inbox = block.get("receiving_inbox") or "any"
    inboxes = [_unwrap_id(i) for i in block.get("selected_integrated_inboxes") or []]
    out: dict[str, Any] = {"receiving_inbox": receiving_inbox}
    if inboxes or receiving_inbox == "selected_integrated_inboxes":
        out["selected_integrated_inboxes"] = inboxes
    return out


_TRIGGER_BUILDERS: dict[str, Any] = {
    "manual": _trigger_manual,
    "new_entity_created": _trigger_new_entity_created,
    "activity_logged": _trigger_activity_logged,
    "on_or_around_date": _trigger_on_or_around_date,
    "webhook": _trigger_webhook,
    "field_updated": _trigger_field_updated,
    "schedule": _trigger_schedule,
    "scheduled_activity_overdue": _trigger_scheduled_activity_overdue,
    "form_submitted": _trigger_form_submitted,
    "survey_submitted": _trigger_survey_submitted,
    "email_received": _trigger_email_received,
    "stage_updated": _trigger_stage_updated,
}

# One line per wired trigger type, for `kizen automations step-types list`.
TRIGGER_PURPOSES: dict[str, str] = {
    "manual": "a user starts it on a record",
    "new_entity_created": "a record is created",
    "activity_logged": "an activity of a given type is logged",
    "on_or_around_date": "a date field on the record comes around",
    "webhook": "an external system calls its URL",
    "field_updated": "a field on the record changes",
    "schedule": "a recurring schedule (an rrule)",
    "scheduled_activity_overdue": "a scheduled activity goes overdue",
    "form_submitted": "a form on the target object is submitted",
    "survey_submitted": "a survey on the target object is submitted",
    "email_received": "the Contact emails in (Contact automations only)",
    "stage_updated": "a record moves between stages (pipelines only)",
}


# ---------------------------------------------------------------------------
# Known enum choices — enriching a real 400, not rejecting a spec value
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KnownChoices:
    """Values this repo has confirmed for one enum-typed field, plus where
    that confirmation came from.

    Deliberately not "the enum" — for every field these tables cover, what's
    here is a partial, unreviewed sample of values seen live or in a fixture,
    not an exhaustive set the server enforces. Used only to enrich a real
    400's message (:func:`known_choices_addendum`); never to reject a spec
    value the server hasn't rejected yet.
    """

    values: tuple[str, ...]
    source: str


_SCHEMA_2026_10_30 = "GET /api/docs/schema, 2026-10-30"
_SCHEMA_2026_11_25 = "GET /api/docs/schema, 2026-11-25"
_SCHEMA_2026_12_08 = "GET /api/docs/schema, 2026-12-08"

# `KNOWN_ENUM_CHOICES` (steps, next to `_STEP_BUILDERS` below) and
# `KNOWN_ENUM_CHOICES_TRIGGERS` (triggers, here) are keyed by
# `(step_or_trigger_type, dotted_field_path)`, never by bare field name —
# automation steps use at least three different enums all named `type`
# (`assign_team_member`, `assigned_to`, the notify steps' `team_member`),
# so a flat `field_name → choices` table would mismatch the moment it
# touched an ambiguous name.
#
# Not exhaustive. Add an entry the moment a value is confirmed elsewhere in
# this repo (a fixture, a docstring, a drift finding, or a captured live
# session). The registry is the error-path source. `kizen automations
# step-types show` prints the values a user needs to write a first spec.
KNOWN_ENUM_CHOICES_TRIGGERS: dict[str, dict[str, KnownChoices]] = {
    "email_received": {
        "receiving_inbox": KnownChoices(
            values=("any", "selected_integrated_inboxes"),
            source="tests/fixtures/automations/email_received.raw.json",
        ),
    },
    "on_or_around_date": {
        "date_offset": KnownChoices(
            values=("on_day", "on_day_and_time", "days_before", "days_after"),
            source=(
                "tests/fixtures/automations/kitchen_sink_triggers.raw.json, "
                "on_or_around_date_goto.raw.json"
            ),
        ),
        "period": KnownChoices(values=("am", "pm"), source=_SCHEMA_2026_10_30),
        "past_date_action": KnownChoices(
            values=(
                "proceed_down_met_path",
                "proceed_down_not_met_path",
                "wait_for_not_met_path_delay",
            ),
            source=_SCHEMA_2026_10_30,
        ),
    },
}


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


_ACTION_STEP_TYPES = {
    "assign_team_member",
    "audio_transcription",
    "call_llm",
    "change_field_value",
    "change_tags",
    "code_step",
    "plugin_code_step",
    "create_related_entity",
    "delete_scheduled_activity",
    "archive_record",
    "call_automation",
    "file_content_extraction",
    "find_single_record",
    "go_to_automation_step",
    "http_request",
    "initialize_variable",
    "math_operator",
    "modify_automation",
    "modify_related_entities",
    "modify_related_entities_automation",
    "notify_member_via_email",
    "notify_member_via_text",
    "request_info_via_text",
    "return_values",
    "schedule_activity",
    "search_records",
    "send_email",
    "send_related_contact_email",
    "send_text",
    "send_related_contact_text",
    "start_automation",
    "update_pipeline_status",
    "update_variable",
    "stop_execution",
}


# Read with no config block at all, so none is written either.
_CONFIGLESS_STEP_TYPES = frozenset({"branch", "merge_branches", "next_or_finish"})


def _prefix_for(step_type: str) -> str:
    return "action" if step_type in _ACTION_STEP_TYPES else "step"


def _action_on_failure(step_type: str, value: str) -> str:
    """What Kizen accepts: a condition can't `notify_continue`, and a
    return_values step only takes `notify_pause` (confirmed live 2026-12-08)."""
    if step_type == "return_values" or (
        step_type == "condition" and value == "notify_continue"
    ):
        return "notify_pause"
    return value


def _block_field_for(step_type: str) -> str:
    """Map step_type to its config field on AutomationStepDef."""
    if step_type in ("condition", "delay", "goal", "loop"):
        return f"step_{step_type}"
    return f"action_{step_type}"


NO_MOVE_STAGE_STEP = (
    "Kizen's automation builder has no move-stage step. Move the record with a "
    "change_field_value step on the stage field: "
    '{"step_type": "change_field_value", "action_change_field_value": '
    '{"field_ref": "stage", "specific_field_value": "<stage name>"}}'
)

# Kizen saves a stop without an action, but a run that reaches it never
# finishes (confirmed live 2026-10-30), so the spec path never sends one.
_STOP_EXECUTION_DEFAULT_ACTION = "stop_and_complete"

# The builder's Append or Replace default for a new array update (2026-11-10).
_ARRAY_UPDATE_DEFAULT_RESOLUTION = "add_only"


def _build_step_payloads(
    auto: AutomationDef, ctx: LiveContext, warnings: list[Finding] | None
) -> list[dict[str, Any]]:
    """Every step's payload. When steps can't be built, one error carries
    them all, so one dry run reports every step; a lone failure raises as
    it is."""
    built: list[dict[str, Any]] = []
    failed: list[tuple[int, AutomationStepDef, PlanError]] = []
    for i, step in enumerate(auto.steps):
        try:
            built.append(_build_step_payload(step, auto, ctx))
        except PlanError as e:
            failed.append((i, step, e))
    if not failed:
        return built
    if len(failed) == 1 and not isinstance(failed[0][2], SpecProblems):
        raise failed[0][2]
    errors: list[Finding] = []
    warnings = list(warnings or [])
    for i, step, problem in failed:
        if isinstance(problem, SpecProblems):
            errors.extend(problem.errors)
            warnings.extend(problem.warnings)
            continue
        prefix = f"step '{step.key}': "
        message = str(problem)
        if message.startswith(prefix):
            errors.append(Finding(message[len(prefix) :], step=step.key, index=i))
        else:
            errors.append(Finding(message))
    raise SpecProblems(errors, warnings)


def _build_step_payload(
    step: AutomationStepDef, auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    branch = step.parent_branch or ""
    p: dict[str, Any] = {
        "key": step.key,
        "parent_key": step.parent_key,
        "parent_yes_no": branch,
        "parent_condition": branch,
        "type": step.step_type,
        "prefix": _prefix_for(step.step_type),
        "order": step.order,
        "user_description": step.user_description,
        "action_on_failure": _action_on_failure(step.step_type, step.action_on_failure),
        "should_skip_execution": step.should_skip_execution,
        "goal_type": step.step_type == "goal",
    }
    if step.id:
        p["id"] = step.id
    if step.description:
        p["description"] = step.description
    # Emitted only when set, so a spec that predates them builds unchanged.
    # A loop is always an initiator: the server stores true even when false
    # is sent (confirmed live 2026-10-27).
    if step.is_branch_group_initiator or step.step_type == "loop":
        p["is_branch_group_initiator"] = True
    if step.continue_with_branch is not None:
        p["continue_with_branch"] = step.continue_with_branch
    if step.error_notification_severity_level is not None:
        p["error_notification_severity_level"] = step.error_notification_severity_level

    if step.step_type in _CONFIGLESS_STEP_TYPES:
        return p
    if step.step_type == "update_pipeline_status":
        raise PlanError(f"step '{step.key}': {NO_MOVE_STAGE_STEP}")
    builder = _STEP_BUILDERS.get(step.step_type)
    if builder is None:
        raise PlanError(
            f"step type '{step.step_type}' not yet supported. "
            f"Supported: {sorted(_STEP_BUILDERS)}"
        )

    cfg_field = _block_field_for(step.step_type)
    spec_block = getattr(step, cfg_field, None)
    block_dict: dict[str, Any] = _to_dict(spec_block)
    # `_to_dict` drops nulls, but these remove the live schema or fallback.
    if step.step_type in _LLM_STEP_TYPES and spec_block is not None:
        for k in ("output_format", "fallback_model_name"):
            if k in spec_block.model_fields_set:
                block_dict.setdefault(k, None)
    _reject_unhonoured_keys(builder, block_dict, f"step '{step.key}' {cfg_field}")
    _reject_unhonoured_goal_trigger_keys(
        step.step_type, block_dict, f"step '{step.key}'"
    )
    try:
        block_dict = _resolve_goal_trigger_stages(step.step_type, block_dict, auto, ctx)
        wire_block = builder(block_dict, auto, ctx)
        _render_text_html(step.step_type, wire_block, auto, ctx)
    except (PlanError, VariableReferenceError) as e:
        raise PlanError(f"step '{step.key}': {e}") from e
    if step.step_type == "stop_execution":
        wire_block.setdefault("action", _STOP_EXECUTION_DEFAULT_ACTION)
    if (
        step.step_type == "update_variable"
        and not step.id
        and wire_block.get("value_resolution") is None
        and _declared_variables(auto.steps)
        .get(wire_block.get("variable"), {})
        .get("is_array")
    ):
        wire_block["value_resolution"] = _ARRAY_UPDATE_DEFAULT_RESOLUTION
    _resolve_llm_plugin_app(step.step_type, step.key, wire_block, ctx)
    problem = _built_block_problem(step.step_type, step.key, wire_block, auto, ctx)
    if problem:
        raise PlanError(problem)
    if (
        step.step_type == "plugin_code_step"
        and spec_block is not None
        and not _sets_secrets(spec_block)
    ):
        live_block = (ctx.live_steps.get(step.id or "") or {}).get(cfg_field) or {}
        # An update keeps a live pin the spec leaves out.
        planned = dict(wire_block)
        if "preview_user_id" not in spec_block.model_fields_set:
            planned["preview_user_id"] = live_block.get("preview_user_id")
        if not runs_same_plugin_step(planned, live_block):
            wire_block["secrets"] = declared_secrets(step.key, planned, ctx)
    p[cfg_field] = wire_block
    return p


def _to_dict(block: Any) -> dict[str, Any]:
    """Coerce a typed Pydantic config or a raw dict to a dict.

    Some config blocks (e.g. ``action_stop_execution``) are typed as
    ``dict[str, Any]`` rather than Pydantic models; this lets the dispatch
    treat both shapes uniformly.
    """
    if block is None:
        return {}
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", exclude_none=True)
    if isinstance(block, dict):
        return dict(block)
    return {}


# --- per-type step builders ------------------------------------------------


def _normalize_llm_decision(ld: Any) -> Any:
    """llm_decision conditions read business_plugin_app expanded (including
    obfuscated secret values — never echo back); write takes
    business_plugin_app_id. The fallback's app reads and writes the same way.
    ``is_model_deprecated`` is read-only, and a sent value is ignored
    (confirmed live 2026-12-08)."""
    if not isinstance(ld, dict):
        return ld
    unsent = (
        "business_plugin_app",
        "fallback_model_name",
        "fallback_business_plugin_app",
        "fallback_business_plugin_app_id",
        "is_model_deprecated",
    )
    out = {k: v for k, v in _strip(ld).items() if k not in unsent and v is not None}
    bpa_id = ld.get("business_plugin_app_id") or _unwrap_id(
        ld.get("business_plugin_app")
    )
    if bpa_id:
        out["business_plugin_app_id"] = bpa_id
    return {**out, **_fallback_keys(ld)}


# `yes_steps`/`no_steps` mirror the linkage that `parent_key`/`parent_yes_no`
# carry on write.
@honours(
    "type",
    "llm_decision",
    "filter_config",
    "group_ids",
    "groups",
    unsent_on_read=("yes_steps", "no_steps"),
)
def _step_condition(
    block: dict[str, Any], auto: AutomationDef, _ctx: LiveContext
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": block.get("type", "custom_filter"),
        "llm_decision": _normalize_llm_decision(block.get("llm_decision")),
    }
    if block.get("filter_config") is not None:
        _refuse_merge_fields(block["filter_config"])
        out["filter_config"] = _render_filter_config(
            block["filter_config"], auto.target_object, _declared_variables(auto.steps)
        )
    # in_group conditions: reads expand to `groups: [{id, name, …}]`;
    # writes take `group_ids: [uuid]`.
    if block.get("group_ids"):
        out["group_ids"] = [_unwrap_id(g) or g for g in block["group_ids"]]
    elif block.get("groups"):
        out["group_ids"] = [_unwrap_id(g) for g in block["groups"] if _unwrap_id(g)]
    # NEVER set yes_step_ids / no_step_ids — server crashes.
    return out


def _declared_variables(steps: Any) -> dict[str, dict[str, Any]]:
    """The variable declarations by name, for a filter spec's ``"variable"``:
    ``initialize_variable`` steps, then the ``search_records`` destinations
    they don't declare (entity arrays of the searched object). ``steps`` are
    spec steps, or a translated payload's wire steps (`steps add`/`edit`)."""
    steps = [_to_dict(s) for s in steps]
    declared: dict[str, dict[str, Any]] = {}
    for s in steps:
        var = _to_dict(s.get("action_initialize_variable")).get("variable")
        if isinstance(var, dict) and var.get("name"):
            declared[var["name"]] = {
                "data_type": var.get("data_type"),
                "is_array": bool(var.get("is_array")),
                "data_subtype": _unwrap_id(var.get("data_subtype")),
            }
    for s in steps:
        block = _to_dict(s.get("action_search_records"))
        name = _unwrap_variable_name(block.get("destination_variable"))
        if name and name not in declared:
            obj = block.get("custom_object")
            declared[name] = {
                "data_type": "entity",
                "is_array": True,
                "data_subtype": _api_name_of(obj) or _unwrap_id(obj),
            }
    return declared


def _condition_rules_problem(key: str, block: dict[str, Any]) -> str | None:
    """Why a built ``step_condition`` has nothing to evaluate, or None.

    The API accepts a condition with no rules, but the Kizen UI shows an
    error on the step. Checked on spec and patch paths only: live reads of
    automations that already carry one must keep working.
    """
    kind = block.get("type")
    if kind in ("in_group", "not_in_group"):
        if not block.get("group_ids"):
            return f"condition step '{key}' ({kind}) has no group_ids"
    elif kind == "custom_filter":
        query = (block.get("filter_config") or {}).get("query")
        if not query:
            return f"condition step '{key}' has no filter rules"
        for i, group in enumerate(query):
            if not group.get("filters"):
                return f"condition step '{key}' has an empty rule group (query[{i}])"
    return None


def _inbox_selection_problem(triggers: list[dict[str, Any]]) -> str | None:
    """Why an email_received trigger can never fire, or None.

    The server saves "selected inboxes" with an empty list (200, 2026-10-14).
    Checked on spec and patch paths only, so live reads still re-PUT it.
    """
    for t in triggers:
        if t.get("type") != "email_received":
            continue
        block = t.get("trigger_email_received_from_contact") or {}
        selected = block.get("receiving_inbox") == "selected_integrated_inboxes"
        if selected and not block.get("selected_integrated_inboxes"):
            return (
                f"trigger '{t.get('key')}' (email_received): receiving_inbox "
                "'selected_integrated_inboxes' needs at least one inbox UUID "
                "in selected_integrated_inboxes"
            )
    return None


def _scalar_value_resolution_problem(
    key: str, block: dict[str, Any], auto: AutomationDef
) -> str | None:
    """Why a built ``action_update_variable`` sets value_resolution on a
    scalar variable, or None.

    The server 400s it (confirmed live 2026-10-14). Only a variable the spec
    defines exactly once is checked; anything else is left to the server.
    Spec and patch paths, like ``_condition_rules_problem``. ``auto.steps`` may be
    typed spec steps or a live payload's raw wire dicts.
    """
    name = block.get("variable")
    if block.get("value_resolution") is None or not isinstance(name, str):
        return None
    inits = [
        _to_dict(_to_dict(s).get("action_initialize_variable")) for s in auto.steps
    ]
    defs = [
        v
        for v in (i.get("variable") for i in inits)
        if isinstance(v, dict) and v.get("name") == name
    ]
    if len(defs) != 1 or defs[0].get("is_array"):
        return None
    return (
        f"update_variable step '{key}' sets value_resolution on '{name}', "
        "which isn't an array variable. The server takes it on array "
        "variables only."
    )


def _find_single_record_problem(
    key: str, block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> str | None:
    """Why a built ``action_find_single_record`` would be refused, or None:
    a filter type without what it filters by, which Kizen takes for
    custom_filter, and a destination Kizen refuses with a less useful
    message (confirmed live 2026-11-25)."""
    where = f"find_single_record step '{key}'"
    filter_type = block.get("filter_type")
    if filter_type == "custom_filter" and not block.get("filter_config"):
        return (
            f"{where}: filter_type custom_filter needs filter_config; use "
            "all_records to search every record"
        )
    if filter_type in ("in_group", "not_in_group") and not block.get("filter_groups"):
        return f"{where}: filter_type {filter_type} needs filter_groups"
    destination = block.get("destination") or {}
    kind = destination.get("type")
    if auto.type == "global" and kind not in (
        "automation_variable",
        "automation_entity_variable_field",
    ):
        return (
            f"{where}: a global automation can write the found record only to "
            "a variable or a record variable's field"
        )
    if kind == "automation_variable":
        name = str(destination.get("variable") or "")
        searched = block["custom_object"]["id"]
        subtype = _declared_variables(auto.steps).get(name, {}).get("data_subtype")
        if isinstance(subtype, str) and not is_uuid(subtype):
            subtype = ctx.object_uuid(subtype)
        if subtype != searched:
            obj = ctx.object_data(searched).get("api_name") or searched
            return (
                f"{where}: destination variable '{name}' must be an entity "
                f"variable of {obj}"
            )
    return None


def _plugin_step_manifest(
    block: dict[str, Any], ctx: LiveContext
) -> dict[str, Any] | str | None:
    """The bootstrap manifest of a built plugin step, why it has none, or None
    when it can't be checked: a step pinned to a user's preview, a business
    app bootstrap shows as the viewer's own preview (either can ship other
    steps than the live version), or a failed bootstrap read."""
    if block.get("preview_user_id"):
        return None
    installs = ctx.plugin_installs()
    if installs is None:
        return None
    api_name = str(block.get("plugin_app_api_name"))
    if api_name in viewer_previews(ctx.business_apps()):
        return None
    install = installs.get(api_name)
    if not isinstance(install, dict):
        key = key_for_base(ctx.business_apps(), api_name)
        hint = (
            f"; a business app takes its full api_name, '{key}'."
            if key
            else did_you_mean(api_name, sorted(installs)) or "."
        )
        return (
            f"no install '{api_name}' in '{ctx.env}'{hint} "
            "Run kizen business-apps list."
        )
    steps = install.get("automation_action_configs") or []
    name = str(block.get("action_step_api_name"))
    step = next((s for s in steps if s.get("action_step_api_name") == name), None)
    if step is None:
        names = [str(s.get("action_step_api_name")) for s in steps]
        hint = did_you_mean(name, names)
        return (
            f"'{api_name}' ships no step '{name}'{hint or '.'} "
            f"Run kizen business-apps steps {api_name}."
        )
    return step


def _plugin_step_problem(
    key: str, block: dict[str, Any], ctx: LiveContext
) -> str | None:
    """Why Kizen would 400 a built ``action_plugin_code_step``, or None: an
    install it can't find, a step the install doesn't ship, or a required
    input or output left unbound (confirmed live 2026-12-03)."""
    where = f"plugin_code_step step '{key}'"
    manifest = _plugin_step_manifest(block, ctx)
    if manifest is None:
        return None
    if isinstance(manifest, str):
        return f"{where}: {manifest}"
    missing, unknown = [], []
    for side in ("inputs", "outputs"):
        bound = {p.get("name") for p in block.get(side) or []}
        known = {p.get("name") for p in manifest.get(side) or []}
        missing += [
            f"{side[:-1]} '{p['name']}'"
            for p in manifest.get(side) or []
            if p.get("required") and p.get("name") not in bound
        ]
        unknown += [f"'{name}'" for name in bound - known]
    if not missing:
        return None
    api_name = block.get("plugin_app_api_name")
    step = manifest.get("action_step_api_name")
    takes_none = (
        f" It binds {', '.join(sorted(unknown))}, which '{step}' doesn't take."
        if unknown
        else ""
    )
    return (
        f"{where}: '{step}' needs {', '.join(missing)}, which the step doesn't "
        f"bind.{takes_none} Run kizen business-apps steps {api_name} {step}."
    )


def _sets_secrets(block: Any) -> bool:
    """Whether a spec's step block has `secrets`, an empty list included."""
    return block is not None and "secrets" in block.model_fields_set


def runs_same_plugin_step(block: dict[str, Any], live: dict[str, Any]) -> bool:
    """Whether a built plugin step runs what the live one runs. If not, its
    secrets start over: the old step's are neither what it reads nor its app's
    to see. Moving from a preview to the published app counts as a change,
    since a preview step isn't given its secrets."""
    if live.get("preview_user_id") and not block.get("preview_user_id"):
        return False
    keys = ("plugin_app_api_name", "action_step_api_name")
    return all(block.get(k) == live.get(k) for k in keys)


def mark_recreated_secrets(
    raw: dict[str, Any], names: Callable[[], set[str] | None]
) -> None:
    """Clear `deleted` on each step secret in a live read that the business has
    again. After a delete and recreate under one name the step still reads
    `deleted: true`, but a write naming it grants the new secret (confirmed
    live 2026-12-22). ``names`` is called only if a step holds a deleted one."""
    deleted = [
        s
        for step in raw.get("steps") or []
        for field in ("action_code_step", "action_plugin_code_step")
        for s in (step.get(field) or {}).get("secrets") or []
        if s.get("deleted")
    ]
    existing = (names() or set()) if deleted else set()
    for s in deleted:
        s["deleted"] = s["name"] not in existing


def declared_secrets(
    key: str, block: dict[str, Any], ctx: LiveContext
) -> list[dict[str, Any]]:
    """The secrets a built plugin step's app declares for it, as the builder
    grants them. A marketplace install's secret is named `<install
    api_name>__<name>`, and Kizen 400s a name that isn't on the business
    (confirmed live 2026-12-22), so that one is left out, with a line in
    ``ctx.secret_warnings``. A business app's names are assumed to follow."""
    manifest = _plugin_step_manifest(block, ctx)
    if not isinstance(manifest, dict) or not manifest.get("secrets"):
        return []
    api_name = block["plugin_app_api_name"]
    declared = [f"{api_name}__{name}" for name in manifest["secrets"]]
    existing = ctx.integration_secret_names()
    if existing is None:
        ctx.secret_warnings[key] = [
            f"step '{key}': its app declares {', '.join(declared)}, but the "
            "business's secrets can't be read, so the step is saved without "
            "them. Set its `secrets`."
        ]
        return []
    ctx.secret_warnings[key] = [
        f"step '{key}': its app declares secret '{name}', which isn't on "
        f"'{ctx.env}', so the step runs without it."
        for name in declared
        if name not in existing
    ]
    return _secret_names([name for name in declared if name in existing])


def plugin_binding_warnings(steps: list[dict[str, Any]], ctx: LiveContext) -> list[str]:
    """One warning per input or output a wire plugin step binds that its
    manifest doesn't have, and per declared secret it wasn't granted. Kizen
    saves such an input or output, but the step never receives it (confirmed
    live 2026-12-03)."""
    warnings = []
    for wire in steps:
        if wire.get("type") != "plugin_code_step":
            continue
        warnings += ctx.secret_warnings.get(str(wire.get("key")), [])
        block = wire.get("action_plugin_code_step") or {}
        manifest = _plugin_step_manifest(block, ctx)
        if not isinstance(manifest, dict):
            continue
        step = manifest.get("action_step_api_name")
        for side in ("inputs", "outputs"):
            known = [str(p.get("name")) for p in manifest.get(side) or []]
            for p in block.get(side) or []:
                name = str(p.get("name"))
                if name not in known:
                    warnings.append(
                        f"step '{wire.get('key')}': plugin step '{step}' takes no "
                        f"{side[:-1]} '{name}'{did_you_mean(name, known) or '.'} Kizen "
                        "saves it, but the step never receives it."
                    )
    return warnings


def _built_block_problem(
    step_type: str,
    key: str,
    block: dict[str, Any],
    auto: AutomationDef,
    ctx: LiveContext,
) -> str | None:
    """Why a built step config block is wrong, or None: what the API would
    accept anyway, or reject only at apply with a less useful message. The
    checks `automations create`/`update`, `steps add` and `steps edit`
    share; live reads skip them so existing automations still translate.
    A check that can name the path in the step raises `SpecProblems` instead.
    """
    if step_type == "condition":
        return _condition_rules_problem(key, block)
    if step_type == "goal":
        findings = [
            f
            for i, t in enumerate(block["triggers"])
            if (
                f := _date_field_finding(
                    t.get("trigger_on_or_around_date"),
                    auto,
                    ctx,
                    path=f"step_goal.triggers[{i}].trigger_on_or_around_date",
                    fix="on_day with time and period",
                    step=key,
                )
            )
        ]
        if findings:
            raise SpecProblems(findings)
        return _inbox_selection_problem(block["triggers"])
    if step_type == "update_variable":
        return _scalar_value_resolution_problem(key, block, auto)
    if step_type == "find_single_record":
        return _find_single_record_problem(key, block, auto, ctx)
    if step_type == "return_values":
        return _return_values_problem(key, block, auto, ctx)
    if step_type == "assign_team_member":
        return _assign_team_member_problem(key, block, auto, ctx)
    if step_type in _LLM_STEP_TYPES and (problem := _output_format_problem(key, block)):
        return problem
    if step_type == "call_llm":
        return _llm_tools_pairing_problem(key, block)
    if step_type == "create_related_entity":
        return _contact_creation_problem(key, block, ctx) or _new_entity_fields_problem(
            key, block, ctx
        )
    if step_type in ("code_step", "plugin_code_step"):
        findings = _to_many_related_field_findings(step_type, key, block, auto, ctx)
        if findings:
            raise SpecProblems(findings)
        for inp in block.get("inputs") or []:
            if inp["input_type"] != "entity_variable_field":
                continue
            problem = _record_variable_problem(inp["variable"]["name"], auto)
            if problem:
                return f"step '{key}': {step_type} input '{inp['name']}': {problem}"
    if step_type == "plugin_code_step" and ctx.refuse_unsaveable_steps:
        return _plugin_step_problem(key, block, ctx)
    if step_type == "schedule_activity":
        finding = _date_field_finding(
            (block.get("schedule") or {}).get("on_or_around_date"),
            auto,
            ctx,
            path="action_schedule_activity.schedule.on_or_around_date",
            step=key,
            fix="on_day with time",
        )
        if finding:
            raise SpecProblems([finding])
    if step_type == "start_automation" and ctx.refuse_unsaveable_steps:
        problems = inactive_start_targets(
            [{"key": key, "type": step_type, "action_start_automation": block}],
            ctx.automations(),
        )
        return problems[0] if problems else None
    return None


def inactive_start_targets(
    steps: list[dict[str, Any]],
    automations: list[dict[str, Any]],
    *,
    activating: bool = False,
) -> list[str]:
    """One message per `start_automation` or `call_automation` target in wire
    ``steps`` that is inactive in ``automations`` (`list_automations` rows).
    Kizen rejects a POST or PUT carrying such a start_automation step with
    "Automation not found", whatever the record source (confirmed live
    2026-10-30), but accepts a PATCH that activates the automation, the
    ``activating`` case. It saves a call_automation step, and each run then
    pauses (confirmed live 2026-12-08)."""
    by_id = {a.get("id"): a for a in automations}
    out = []
    for step in steps:
        step_type = step.get("type")
        if step_type == "start_automation":
            target_ids = (step.get("action_start_automation") or {}).get(
                "automation_ids"
            ) or []
        elif step_type == "call_automation":
            target_ids = [
                (step.get("action_call_automation") or {}).get("target_automation_id")
            ]
        else:
            continue
        for target_id in target_ids:
            target = by_id.get(target_id)
            if target is None or target.get("active"):
                continue
            name = target.get("api_name")
            inactive = (
                f"step '{step.get('key')}': {step_type} target '{name}' is inactive."
            )
            if step_type == "call_automation":
                out.append(
                    f'{inactive} Each run will pause with "Called agentic '
                    'workflow is deleted or inactive" until you run kizen '
                    f"automations activate {name}."
                )
            elif activating:
                out.append(f"{inactive} Run kizen automations activate {name} first.")
            else:
                out.append(
                    f'{inactive} Kizen rejects the step with "Automation not '
                    f'found". Run kizen automations activate {name} first.'
                )
    return out


def _return_values_problem(
    key: str, block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> str | None:
    """Why a built ``action_return_values`` would be refused, or None: each
    return variable takes exactly one value. Kizen's 400 ("Must define
    exactly one value for every return variable.") names none of them."""
    returned = []
    for s in auto.steps:
        variable = _to_dict(_to_dict(s).get("action_initialize_variable")).get(
            "variable"
        )
        if not isinstance(variable, dict) or not variable.get("name"):
            continue
        flag = variable.get("is_return_variable")
        if flag or (flag is None and variable["name"] in ctx.live_return_variables):
            returned.append(variable["name"])
    assigned = Counter(
        _unwrap_variable_name((a.get("destination") or {}).get("variable"))
        for a in block.get("assignments") or []
    )
    parts = [
        f"{label}: {', '.join(names)}"
        for label, names in (
            ("missing", [n for n in returned if n not in assigned]),
            ("not return variables", [str(n) for n in assigned if n not in returned]),
            ("more than once", [n for n in returned if assigned[n] > 1]),
        )
        if names
    ]
    if not parts:
        return None
    return (
        f"return_values step '{key}' must give each return variable one value; "
        + "; ".join(parts)
    )


def _contact_creation_problem(
    key: str, block: dict[str, Any], ctx: LiveContext
) -> str | None:
    """Kizen rejects a create_related_entity on Contacts at create, with a
    400 that doesn't say what to do instead (confirmed live 2026-10-30)."""
    target = block.get("target_custom_object")
    if not target or target != ctx.object_uuid("client_client"):
        return None
    return (
        f"step '{key}': Kizen can't create a Contact from create_related_entity "
        '("contact creation not supported"). Create it in a code_step with POST '
        '/records/client_client/add — see "Find or create a Contact by email" in '
        "kizen docs show automation-patterns."
    )


def _new_entity_fields_problem(
    key: str, block: dict[str, Any], ctx: LiveContext
) -> str | None:
    """Kizen refuses these three as new entity fields (confirmed live
    2026-12-08); the step has its own keys for them."""
    target = block.get("target_custom_object")
    if not target:
        return None
    for item in block.get("new_entity_fields") or []:
        field = ctx.field_by_id(target, item.get("field_to_modify"))
        name = field and (field.get("name") or field.get("api_name"))
        if name in ("name", "owner", "stage"):
            return (
                f"step '{key}': new_entity_fields can't set {name}; use "
                "new_entity_name, new_entity_owner_type or new_entity_stage"
            )
    return None


def _llm_tools_pairing_problem(key: str, block: dict[str, Any]) -> str | None:
    """The write rejects a call_llm step with only one of the pair."""
    server, account = block.get("mcp_server_id"), block.get("run_tools_as_id")
    if server and not account:
        return (
            f"step '{key}': mcp_server is set without run_tools_as. Kizen runs "
            "an MCP server's tools as a service account, so set both or neither."
        )
    if account and not server:
        return (
            f"step '{key}': run_tools_as is set without mcp_server. "
            "Set both or neither."
        )
    return None


_LLM_STEP_TYPES = ("call_llm", "file_content_extraction", "audio_transcription")


def _output_format_problem(
    key: str, block: dict[str, Any], *, kept: bool = False
) -> str | None:
    """Why a built AI step's ``output_format`` is wrong, or None. Kizen checks
    the schema itself and the destination's type, with messages that name the
    problem; `{}` it stores as no schema (confirmed live 2026-12-22). ``kept``
    says the schema is the live one, which the author left out."""
    schema = block.get("output_format")
    if schema is None:
        return None
    if not isinstance(schema, dict):
        return (
            f"step '{key}': output_format must be a JSON Schema object, not a "
            f"{type(schema).__name__}"
        )
    if not schema:
        return (
            f"step '{key}': output_format is empty, which Kizen stores as no "
            "schema. Give it a JSON Schema, or null to remove the live one."
        )
    count = len(block.get("destinations") or [])
    if count != 1 and kept:
        return (
            f"step '{key}': the live step has an output_format (JSON Schema), "
            "which stays when it's left out, and it needs exactly one "
            f"destination; this one has {count}. Give the step one destination, "
            "or set output_format to null to remove the live schema."
        )
    if count != 1:
        return (
            f"step '{key}': a step with an output_format needs exactly one "
            f"destination, and this one has {count}. Set output_format to null "
            "to remove the schema."
        )
    return None


def _llm_config(step_type: str, block: Any) -> dict[str, Any] | None:
    """The part of a step's config block that names its model: the block of
    an AI step, or a condition's ``llm_decision``. None for any other step."""
    if step_type == "condition" and isinstance(block, dict):
        if block.get("type") != "llm_decision":
            return None
        block = block.get("llm_decision")
    elif step_type not in _LLM_STEP_TYPES:
        return None
    return block if isinstance(block, dict) else None


def _fallback_pair(llm: dict[str, Any]) -> tuple[Any, str | None]:
    """The fallback model and its plugin app's id, from a built block or a
    live read, which expands the app."""
    return llm.get("fallback_model_name"), (
        llm.get("fallback_business_plugin_app_id")
        or _unwrap_id(llm.get("fallback_business_plugin_app"))
    )


def _fallback_keys(block: dict[str, Any]) -> dict[str, Any]:
    """The fallback keys a built LLM block sends: none when ``block`` leaves
    the model out, both null for a null model, which removes the live one."""
    name, app_id = _fallback_pair(block)
    if "fallback_model_name" not in block:
        if app_id:
            raise PlanError("fallback_business_plugin_app_id needs fallback_model_name")
        return {}
    if name is None:
        return {"fallback_model_name": None, "fallback_business_plugin_app_id": None}
    # A Kizen AI fallback always reads back without its app, and another can
    # (confirmed live 2026-12-22).
    app = {"fallback_business_plugin_app_id": app_id} if app_id else {}
    return {"fallback_model_name": name, **app}


def _settle_live_fallback(
    step_type: str, key: str, block: Any, live_block: Any
) -> tuple[bool, str | None]:
    """Put the live fallback on a built block that leaves it out, as Kizen
    keeps it, and say whether it did. When the edit makes the primary that
    same model, null the fallback instead and return a warning: Kizen would
    save both as one model, which is no fallback (confirmed live 2026-12-22)."""
    llm, live = _llm_config(step_type, block), _llm_config(step_type, live_block)
    if not llm or not live or "fallback_model_name" in llm:
        return False, None
    name, app_id = _fallback_pair(live)
    if name is None:
        return False, None
    if name == llm.get("model_name") != live.get("model_name"):
        llm.update(fallback_model_name=None, fallback_business_plugin_app_id=None)
        return False, (
            f"step '{key}': its new model, {name}, is also its live fallback "
            "model, so the fallback is removed. Set fallback_model_name to use "
            "another one."
        )
    llm["fallback_model_name"] = name
    if app_id:
        llm["fallback_business_plugin_app_id"] = app_id
    return True, None


def omit_unchanged_fallbacks(
    steps: list[dict[str, Any]], live_steps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A PUT's steps without each fallback that is already the live one.
    Copies, so a preview of ``steps`` still shows what is kept.

    Kizen keeps what's left out but checks what's sent, so a live fallback it
    no longer accepts would fail an edit of anything else: one that equals the
    primary does (confirmed live 2026-12-22)."""
    live_by_id = {s["id"]: s for s in live_steps if s.get("id")}
    out = []
    for step in steps:
        field = _block_field_for(step["type"])
        live_block = live_by_id.get(step.get("id"), {}).get(field)
        llm = _llm_config(step["type"], step.get(field))
        live = _llm_config(step["type"], live_block)
        if llm and live and _fallback_pair(llm) == _fallback_pair(live):
            llm = {
                k: v
                for k, v in llm.items()
                if k not in ("fallback_model_name", "fallback_business_plugin_app_id")
            }
            if step["type"] == "condition":
                llm = {**step[field], "llm_decision": llm}
            step = {**step, field: llm}
        out.append(step)
    return out


def _deprecated_model_problem(
    where: str, model_name: str, replacement: Any, *, fallback: bool = False
) -> str:
    fix = (
        f"Use {replacement} instead."
        if isinstance(replacement, str) and replacement
        else "Pick a current model from kizen automations llm-models."
    )
    refused = "" if fallback else ", and Kizen refuses to save a step that uses it"
    return f"{where}: {model_name} is deprecated{refused}. {fix}"


# The catalog flag a fallback needs on each step type, and its column in
# `kizen automations llm-models`.
_LLM_SUPPORT = {
    "call_llm": ("supports_call", "call"),
    "file_content_extraction": ("supports_extraction", "extract"),
    "audio_transcription": ("supports_transcription", "transcribe"),
    "condition": ("supports_decision", "decision"),
}


def _resolve_llm_plugin_app(
    step_type: str,
    key: str,
    block: dict[str, Any],
    ctx: LiveContext,
    live_block: dict[str, Any] | None = None,
) -> None:
    """Fill an LLM block's ``business_plugin_app_id`` from the business's
    catalog, as the Kizen UI does, and its fallback's. The write accepts a
    primary without one, or with another provider's, and stores it that way.

    Refuses a model the catalog marks deprecated, which Kizen refuses to
    save; `diff` collects the message in ``ctx.deprecated_models`` instead.
    ``live_block`` is the live step's, in `steps edit`: a fallback that is
    already live isn't sent, so it isn't checked."""
    llm = _llm_config(step_type, block)
    if not llm or not llm.get("model_name"):
        return
    _resolve_model_app(step_type, key, llm, ctx)
    name, app_id = _fallback_pair(llm)
    if name is None:
        return
    live = _llm_config(step_type, live_block) or {}
    live_name, live_app_id = _fallback_pair(live)
    unchanged = name == live_name and app_id in (None, live_app_id)
    if name == llm["model_name"] and not (unchanged and live.get("model_name") == name):
        raise PlanError(
            f"step '{key}': fallback_model_name is {name}, the step's own "
            "model_name. Pick another model, or null for no fallback."
        )
    if not unchanged:
        _resolve_model_app(step_type, key, llm, ctx, fallback=True)
        # Kizen AI's app isn't stored for a fallback: it saves with or without
        # the id and reads back null (confirmed live 2026-12-22). Left out, so
        # `diff` and `omit_unchanged_fallbacks` see it as unchanged.
        if name.startswith("kizen/"):
            llm.pop("fallback_business_plugin_app_id", None)
    elif live_app_id:
        llm["fallback_business_plugin_app_id"] = live_app_id


def _resolve_model_app(
    step_type: str,
    key: str,
    llm: dict[str, Any],
    ctx: LiveContext,
    *,
    fallback: bool = False,
) -> None:
    """`_resolve_llm_plugin_app` for one of a block's two models. Only a
    fallback must be in the catalog, with support for the step type."""
    prefix = "fallback_" if fallback else ""
    app_key = f"{prefix}business_plugin_app_id"
    where = f"step '{key}'" + (" fallback_model_name" if fallback else "")
    model_name, bpa_id = llm[f"{prefix}model_name"], llm.get(app_key)
    try:
        if fallback or not bpa_id:
            catalog_id = ctx.llm_plugin_app_id(model_name)
            llm[app_key] = bpa_id or catalog_id
        rows = ctx.llm_models()
    except PlanError as e:
        raise PlanError(f"{where}: {e}") from e
    expected = next((r for r in rows if r["model_value"] == model_name), None)
    if fallback:
        flag, column = _LLM_SUPPORT[step_type]
        if expected is None or not expected.get(flag):
            raise PlanError(
                f"{where}: {model_name} can't run this step. Pick a model with a "
                f"mark under '{column}' in kizen automations llm-models."
            )
    if expected and expected.get("is_deprecated"):
        problem = _deprecated_model_problem(
            where, model_name, expected.get("suggested_replacement"), fallback=fallback
        )
        if ctx.refuse_unsaveable_steps:
            raise PlanError(problem)
        # `diff` looks a primary up by its step key.
        ctx.deprecated_models[where if fallback else key] = problem
    if not bpa_id:
        return
    owner = next((r for r in rows if r["business_plugin_app_id"] == bpa_id), None)
    if owner and expected and expected["business_plugin_app_id"] != bpa_id:
        raise PlanError(
            f"step '{key}': {app_key} {bpa_id} is "
            f"{owner['provider_name']}'s, but {model_name} is a "
            f"{expected['provider_name']} model. Leave {app_key} "
            "out and the CLI uses this business's own."
        )


def _render_filter_config(
    fc: dict[str, Any],
    object_api_name: str | None,
    variables: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Accept either a JSON filter spec ({"all"|"any": [...]} — compiled via
    the filtering DSL with field names resolved against ``object_api_name``)
    or a raw filter_config dict (normalized: group ids assigned, null clause
    values rejected).

    ``variables`` (condition and search steps) are the automation's
    declared variables, which a spec condition's ``"variable"``,
    ``"variable_value"``, ``"record_variable"`` and
    ``"record_variable_field"`` may name.

    Kizen writes the editor's layout (``view_model``) on each rule saved
    without one, so a compiled rule carries none. The exceptions carry the
    CLI's: the rules Kizen lays out wrong or not at all (a variable compared
    to a record variable's field, a relative date on a variable or a record
    variable's field, and a record variable's field compared to another's).

    ``object_api_name`` is the condition/search step's own target object —
    the automation's ``target_object`` for a condition step, but a search
    step's own ``custom_object`` (which may differ, e.g. on a
    global automation with no target_object of its own). It's None for a
    global automation's condition step, whose spec may then test variables
    and record variables' fields only.
    """
    from kizen_builder import filtering

    if "all" in fc or "any" in fc:
        if not object_api_name:
            clause = _record_field_clause(fc)
            if clause is not None:
                raise PlanError(
                    f"filter_config clause {json.dumps(clause)} tests a field of "
                    "the automation's record, and a global automation has none. "
                    "On a global automation a condition can test a variable "
                    '("variable_value") or a record variable\'s field '
                    '("record_variable" with "field"); see kizen docs show filters.'
                )
        try:
            with filtering.filter_context(object_api_name or None):
                return filtering.as_filter_config(filtering.from_spec(fc, variables))
        except filtering.VariableReferenceError:
            raise
        except (ValueError, LookupError) as e:
            raise PlanError(f"invalid filter spec: {e}") from e
    try:
        return filtering.normalize_filter_config(fc)
    except ValueError as e:
        raise PlanError(f"invalid filter_config: {e}") from e


def _record_field_clause(spec: Any) -> dict[str, Any] | None:
    """The first clause in a filter spec that tests a field of the filtered
    record (a ``"field"`` with no ``"record_variable"``), or None."""
    if not isinstance(spec, dict):
        return None
    if "field" in spec and "record_variable" not in spec:
        return spec
    for children in (spec.get("all"), spec.get("any")):
        for child in children if isinstance(children, list) else ():
            if (clause := _record_field_clause(child)) is not None:
                return clause
    return None


@honours_all
def _step_delay(
    block: dict[str, Any], _auto: AutomationDef, _ctx: LiveContext
) -> dict[str, Any]:
    # Flat block; reads include unused keys as null (time, variable) which
    # must be dropped on write.
    out = {k: v for k, v in _strip(block).items() if v is not None}
    # Variable-driven delays (value_origin: automation_variable) read the
    # full variable definition; the wire takes the plain name string.
    if isinstance(out.get("variable"), dict):
        out["variable"] = out["variable"].get("name")
    return out


@honours_all
def _step_goal(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Goal steps embed a list of TRIGGERS (wait-until conditions) whose
    blocks read in the same expanded shape as top-level triggers — reuse the
    trigger builders for them."""
    out = {k: v for k, v in _strip(block).items() if k != "triggers" and v is not None}
    # Variable-driven goals read the full variable definition; the wire
    # takes the plain name string.
    if isinstance(out.get("variable"), dict):
        out["variable"] = out["variable"].get("name")
    triggers = []
    for i, t in enumerate(block.get("triggers") or []):
        trigger_type = t.get("trigger_type") or t.get("type")
        if not trigger_type:
            raise PlanError(f"goal trigger {i} has no trigger_type")
        p: dict[str, Any] = {
            "key": _goal_trigger_key(t, i),
            "type": trigger_type,
            "prefix": "trigger",
            "user_description": t.get("user_description") or "",
            "should_skip_execution": t.get("should_skip_execution", False),
            "order": t.get("order") if t.get("order") is not None else i,
        }
        if t.get("id"):
            p["id"] = t["id"]
        if t.get("description"):
            p["description"] = t["description"]
        cfg_field = trigger_config_field(trigger_type)
        nested = _qualify_trigger_field_ref(
            trigger_type, dict(t.get(cfg_field) or {}), auto
        )
        try:
            nested = _resolve_trigger_option_labels(trigger_type, nested, auto, ctx)
        except PlanError as e:
            raise PlanError(f"goal trigger '{p['key']}': {e}") from e
        builder = _TRIGGER_BUILDERS.get(trigger_type)
        p[cfg_field] = builder(nested, ctx) if builder else _strip(nested)
        triggers.append(p)
    out["triggers"] = triggers
    return out


@honours("loop_type", "array_variable", "item_variable")
def _step_loop(
    block: dict[str, Any], _auto: AutomationDef, _ctx: LiveContext
) -> dict[str, Any]:
    # Reads expand both variables; the write takes their names, and their ids
    # are refused (confirmed live 2026-10-27).
    return {
        "loop_type": block.get("loop_type") or "for_each_item",
        "array_variable": _unwrap_variable_name(block.get("array_variable")),
        "item_variable": _unwrap_variable_name(block.get("item_variable")),
    }


@honours_all
def _step_stop_execution(
    block: dict[str, Any], _auto: AutomationDef, _ctx: LiveContext
) -> dict[str, Any]:
    # Block can carry {action, notify}. Drop nulls — the API rejects null for
    # `action` even though live responses contain it. Reads use this builder
    # too and must resend a saved null as it is, so the default for an omitted
    # `action` lives in `_build_step_payload`, the spec path.
    cleaned = _strip(block)
    return {k: v for k, v in cleaned.items() if v is not None}


@honours(
    "record_source",
    "relationship_field_ids",
    "relationship_fields",
    "automation_variable_name",
    "automation_variable",
)
def _step_archive_record(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Write dialect: relationship_field_ids / automation_variable_name (bare
    UUIDs and names); reads return expanded `relationship_fields` objects and
    `automation_variable`. Same trap as start_automation — read-dialect keys
    are silently ignored, so the step would lose its source with no error.
    """
    out: dict[str, Any] = {
        "record_source": block.get("record_source", "this_record"),
    }
    rels = block.get("relationship_field_ids") or block.get("relationship_fields") or []
    ids = [_resolve_field(r, auto, ctx) for r in rels if r]
    out["relationship_field_ids"] = [r for r in ids if r]
    var = block.get("automation_variable_name") or block.get("automation_variable")
    if var:
        out["automation_variable_name"] = (
            var.get("name") if isinstance(var, dict) else var
        )
    return out


def _with_field_id(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """``block`` with a `field_ref` resolved into `field_id`, for the blocks
    whose wire key takes only the UUID: every team-member selector and
    schedule_activity's `on_or_around_date`. A `field_id` beside it wins. A
    live read carries no `field_ref`, so translating one looks nothing up."""
    ref = block.get("field_ref")
    if not ref:
        return block
    rest = {k: v for k, v in block.items() if k != "field_ref"}
    if not rest.get("field_id"):
        rest["field_id"] = _resolve_field_ref(ref, auto, ctx)
    return rest


def _team_member_selector(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Normalize a team-member selector (assign_team_member action,
    team_member/cc_team_member on message steps) to write dialect: *_id keys
    with bare UUIDs (role_id, employee_id, employee_ids, field_id,
    related_field_id). Reads return expanded objects under the bare names.
    """
    block = _with_field_id(block, auto, ctx)
    out: dict[str, Any] = {"type": block.get("type")}
    for read_key, write_key in (
        ("role", "role_id"),
        ("employee", "employee_id"),
        ("field", "field_id"),
        ("related_field", "related_field_id"),
    ):
        val = block.get(write_key) or block.get(read_key)
        if val:
            out[write_key] = _unwrap_id(val) or val
    emps = block.get("employee_ids") or block.get("employees") or []
    ids = [_unwrap_id(e) or e for e in emps if e]
    if ids:
        out["employee_ids"] = ids
    return out


@honours(
    "type",
    "role_id",
    "role",
    "employee_id",
    "employee",
    "field_id",
    "field_ref",
    "field",
    "related_field_id",
    "related_field",
    "employee_ids",
    "employees",
)
def _step_assign_team_member(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    return _team_member_selector(block, auto, ctx)


# Per `type`: each key the selector needs, and what it names. Checked on the
# built block, so the read dialect (`employee`, `field`, …) satisfies it too.
_ASSIGN_TEAM_MEMBER_KEYS: dict[str, tuple[tuple[str, str], ...]] = {
    "team_member": (("employee_id", "a team member's UUID"),),
    "round_robin_role": (("role_id", "a role's UUID"),),
    "round_robin_team_members": (("employee_ids", "team member UUIDs"),),
    "team_selector_field": (
        ("field_id", "a team-selector field on the automation's own object"),
    ),
    "related_team_selector_field": (
        (
            "related_field_id",
            "a single-value relationship field on the automation's own object",
        ),
        ("field_id", "a team-selector field on the object related_field_id points to"),
    ),
}
_SINGLE_VALUE_CARDINALITIES = ("many_to_one", "one_to_one")


def _is_single_value_relationship(field: dict[str, Any]) -> bool:
    """Whether a live field record is a relationship to at most one record
    (many_to_one or one_to_one). False for a to-many relationship, and for
    a field that isn't a relationship."""
    cardinality = (field.get("relation") or {}).get("cardinality")
    return cardinality in _SINGLE_VALUE_CARDINALITIES


_KEYS_ARE_NOT_A_RUN = (
    "A complete selector only means the keys are there, not that a run "
    "assigns anyone (see `kizen automations step-types show assign_team_member`)."
)


def _assign_team_member_problem(
    key: str, block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> str | None:
    """Why a built ``action_assign_team_member`` lacks a key its ``type``
    needs, or names a hop that isn't a single-value relationship field on
    ``target_object``.

    The server 400s each of these at apply (confirmed live 2026-10-16); its
    message for a wrong hop names the field passed, not the one it wanted.
    A pass is necessary, not sufficient: correctly keyed steps still no-op
    on the platform side (see the doc).
    """
    kind = block.get("type") or ""
    for wire_key, what in _ASSIGN_TEAM_MEMBER_KEYS.get(kind, ()):
        if not block.get(wire_key):
            return (
                f"assign_team_member step '{key}' (type {kind}) needs "
                f"{wire_key}: {what}. {_KEYS_ARE_NOT_A_RUN}"
            )
    if kind != "related_team_selector_field" or not auto.target_object:
        return None
    try:
        fields = ctx.object_data(auto.target_object)["fields"]
    except PlanError:
        return None  # can't read the object: leave it to the server
    hop_id = block["related_field_id"]
    hop = next((f for f in fields if f.get("id") == hop_id), None)
    if hop is None:
        return (
            f"assign_team_member step '{key}': related_field_id {hop_id} isn't "
            f"a field on '{auto.target_object}'. It must be the hop from this "
            "object; field_id names the selector on the far object."
        )
    if not _is_single_value_relationship(hop):
        cardinality = (hop.get("relation") or {}).get("cardinality")
        return (
            f"assign_team_member step '{key}': related_field_id is "
            f"'{hop.get('api_name')}' on '{auto.target_object}', which isn't a "
            f"single-value relationship field (field_type "
            f"{hop.get('field_type')}, cardinality {cardinality}). It must be "
            "the hop from this object; field_id names the selector on the far "
            "object."
        )
    return None


# `type` isn't read, but the builder always emits it with the only valid
# value, so a block copied from `steps get` re-applies unchanged.
@honours("type", "step_key", "step", "trigger_key")
def _step_go_to_automation_step(
    block: dict[str, Any], _auto: AutomationDef, _ctx: LiveContext
) -> dict[str, Any]:
    # `step_key` is the spec key of the target step. Server resolves it.
    out: dict[str, Any] = {"type": "go_to_automation_step"}
    if block.get("step_key"):
        out["step_key"] = block["step_key"]
    elif block.get("step"):
        # round-tripped from live: expand the {id, ...} into bare uuid
        out["step_key"] = _unwrap_id(block["step"])
    if block.get("trigger_key"):
        out["trigger_key"] = block["trigger_key"]
    return out


# Kizen requires the block, `{}` at least, and resolves a loop key in `step`
# on write; a read gives the loop's id, which `translate.resolve_exit_loop_targets`
# turns back into its key (confirmed live 2026-11-11).
@honours("loop_to_exit", "step")
def _step_exit_loop(
    block: dict[str, Any], _auto: AutomationDef, _ctx: LiveContext
) -> dict[str, Any]:
    target = block.get("loop_to_exit") or block.get("step")
    return {"step": target} if target else {}


@honours(
    "record_source",
    "resume_paused_automations",
    "relationship_field_ids",
    "relationship_fields",
    "automation_variable_name",
    "automation_variable",
    "automation_ids",
    "automations",
    "automation_api_name",
    "automation_id",
    "automation_variable_overrides",
)
def _step_start_automation(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Write dialect differs from read: automation_ids / relationship_field_ids /
    automation_variable_name (bare UUIDs and names). Read-dialect keys
    (`automations`, `relationship_fields`) are SILENTLY IGNORED by the server
    — the step loses its targets with no error — so always emit write keys.
    """
    out: dict[str, Any] = {
        "record_source": block.get("record_source", "this_record"),
        "resume_paused_automations": block.get("resume_paused_automations") or False,
    }
    rels = block.get("relationship_field_ids") or block.get("relationship_fields") or []
    ids = [_resolve_field(r, auto, ctx) for r in rels if r]
    out["relationship_field_ids"] = [r for r in ids if r]
    var = block.get("automation_variable_name") or block.get("automation_variable")
    if var:
        out["automation_variable_name"] = (
            var.get("name") if isinstance(var, dict) else var
        )
    # automation targets: accept write shape (automation_ids), read shape
    # (automations: [{id, …}]), bare UUIDs, or api_names.
    autos_in: list[Any] = block.get("automation_ids") or block.get("automations") or []
    if not autos_in and block.get("automation_api_name"):
        autos_in = [block["automation_api_name"]]
    if not autos_in and block.get("automation_id"):
        autos_in = [block["automation_id"]]
    out["automation_ids"] = [
        uuid
        for a in autos_in
        if (uuid := _automation_ref_id(a, ctx, "start_automation"))
    ]
    if block.get("automation_variable_overrides"):
        out["automation_variable_overrides"] = _collapse_variable_overrides(
            block["automation_variable_overrides"]
        )
    return out


def _automation_ref_id(ref: Any, ctx: LiveContext, step_type: str) -> str | None:
    """An automation a step points at, as its UUID: from a read's `{id, …}`,
    a UUID, or an api_name."""
    if isinstance(ref, dict):
        return ref.get("id")
    if not isinstance(ref, str):
        return None
    if is_uuid(ref):
        return ref
    uuid = ctx.automation_uuid(ref)
    if uuid is None:
        raise PlanError(f"{step_type} references unknown automation '{ref}'")
    return uuid


@honours(
    "target_automation",
    "target_automation_id",
    "target_record_source",
    "variable_overrides",
    "return_value_assignments",
)
def _step_call_automation(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Runs another automation, waits, and maps what it returns. The target
    goes as `target_automation_id`, a bare UUID: an api_name or a read's
    `target_automation` dict is a 400 (confirmed live 2026-12-08). Every
    source and destination is a value source. A capture without
    `value_resolution` gets `overwrite`, what Kizen's builder saves for a
    variable."""
    target = block.get("target_automation") or block.get("target_automation_id")
    out: dict[str, Any] = {
        "target_automation_id": _automation_ref_id(target, ctx, "call_automation")
    }
    if block.get("target_record_source"):
        out["target_record_source"] = _value_source(
            block["target_record_source"], auto, ctx
        )
    out["variable_overrides"] = [
        {
            "source": _value_source(o["source"], auto, ctx),
            "destination": _value_source(o["destination"], auto, ctx),
        }
        for o in block.get("variable_overrides") or []
    ]
    out["return_value_assignments"] = [
        {
            **_value_assignment(c, auto, ctx),
            "value_resolution": c.get("value_resolution") or "overwrite",
        }
        for c in block.get("return_value_assignments") or []
    ]
    return out


@honours("after_return", "assignments")
def _step_return_values(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Sets what this automation returns to its caller. `after_return` goes
    only when set: Kizen's default is `continue`."""
    out: dict[str, Any] = {
        "assignments": [
            _value_assignment(a, auto, ctx) for a in block.get("assignments") or []
        ]
    }
    if block.get("after_return") is not None:
        out["after_return"] = block["after_return"]
    return out


def _value_assignment(
    item: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """A return_values assignment or a call_automation capture: two value
    sources and `is_required`."""
    return {
        "source": _value_source(item["source"], auto, ctx),
        "destination": _value_source(item["destination"], auto, ctx),
        "is_required": bool(item.get("is_required")),
    }


# Every value-carrying key an override entry can hold, and how the write
# dialect wants it narrowed. Keyed by the payload key rather than by
# `value_source`, deliberately: which key holds the value is observable on
# any entry, and the published `ValueSourceEnum` /
# `WriteAutomationVariableOverrideRequest` pair each key with a source (two
# sources use two keys each). Driving off the key means an override whose
# `value_source` we have never captured still round-trips.
#
# The unwraps follow the schema's types: automation-variable references are
# names, field references UUIDs. `specific_value` is a bare scalar already.
_OVERRIDE_VALUE_KEYS: dict[str, Callable[[Any], Any] | None] = {
    "context_entity_field": _unwrap_id,
    "automation_variable": _unwrap_variable_name,
    "automation_entity_variable": _unwrap_variable_name,
    "automation_entity_variable_field": _unwrap_id,
    "relationship_field": _unwrap_id,
    "related_record_field": _unwrap_id,
    "specific_value": None,
}


def _collapse_variable_overrides(overrides: list[Any]) -> list[dict[str, Any]]:
    """Read dialect is a flat list, one entry per override, every reference
    expanded to a full object (`target_automation`, `variable_to_override`,
    plus one or more `value_source`-specific references). Write dialect
    groups entries by target automation id and narrows each reference — see
    `_OVERRIDE_VALUE_KEYS`. Already-grouped input (hand-authored write
    dialect) passes through unchanged.

    Every non-null value key on the entry is carried across, whether or not
    this code has seen its `value_source` before. That is what keeps an
    automation editable: `activate`, `deactivate` and `steps` all PUT the
    whole automation back, so a step nobody touched must survive the trip.
    Refusing the write instead would strand an automation Kizen itself
    accepted, and dropping the key silently is the bug this function exists
    to fix — a `specific_value` override once collapsed to a payload with no
    value at all while `roundtrip` reported clean.
    """
    has_grouped = any(isinstance(o, dict) and "automation_id" in o for o in overrides)
    has_flat = any(isinstance(o, dict) and "automation_id" not in o for o in overrides)
    if has_grouped and has_flat:
        raise PlanError(
            "automation_variable_overrides mixes grouped (write-dialect) and "
            "flat (read-dialect) entries in one list; expected uniformly one "
            "or the other"
        )
    if has_grouped:
        return overrides

    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for entry in overrides:
        if not isinstance(entry, dict):
            raise PlanError(
                f"automation_variable_overrides entry is not an object: {entry!r}"
            )
        auto_id = _unwrap_id(entry.get("target_automation"))
        if not auto_id:
            raise PlanError(
                f"automation_variable_overrides entry has no target_automation: {entry!r}"
            )
        item: dict[str, Any] = {
            "variable_to_override": _unwrap_variable_name(
                entry.get("variable_to_override")
            ),
            "value_source": entry.get("value_source"),
        }
        for key, unwrap in _OVERRIDE_VALUE_KEYS.items():
            value = entry.get(key)
            if value is None:
                continue
            item[key] = unwrap(value) if unwrap else value
        if auto_id not in groups:
            groups[auto_id] = []
            order.append(auto_id)
        groups[auto_id].append(item)
    return [{"automation_id": aid, "variable_overrides": groups[aid]} for aid in order]


# `actions`, or one flat change whose keys `_change_field_value_action` reads.
@honours(
    "actions",
    "field_resolution",
    "update_mode",
    "field_value_mappings",
    "fields_to_clear",
    "value_type",
    "change_type",
    "field_to_modify",
    "field_ref",
    "field",
    "specific_field_value",
    "context_entity_field",
    "automation_target_relationship_field",
    "related_object",
    "related_object_field",
    "variable",
)
def _step_change_field_value(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Wrap one or more field changes in the wire's `actions: [...]` shape.

    Accepts both:
    * the live-shape ``block["actions"] = [{...}, ...]``
    * a flat single-change form (``field_ref``, ``specific_field_value``, ...)
    """
    actions_in = block.get("actions")
    if not actions_in:
        # Flat → wrap into single-element actions
        flat = {k: v for k, v in block.items() if k != "actions"}
        actions_in = [flat]
    return {
        "actions": [
            _change_field_value_action(a, auto, ctx, auto.target_object)
            for a in actions_in
        ]
    }


def _change_field_value_action(
    a: dict[str, Any],
    auto: AutomationDef,
    ctx: LiveContext,
    field_object: str | None,
) -> dict[str, Any]:
    """One field change. ``field_object`` is the object the field lives on
    (api_name or UUID)."""
    out, field = _field_target(a, auto, ctx, field_object)
    out["update_mode"] = a.get("update_mode") or "update_fields"
    # Read expands each entry to a full field object; write wants bare
    # UUIDs, same as the tag-list handling below.
    out["fields_to_clear"] = [
        _unwrap_id(f) or f for f in (a.get("fields_to_clear") or [])
    ]
    # Dialect quirk: change_field_value actions use `change_type`;
    # modify_related_entities fields_to_modify items use `value_type`.
    # Emit whichever key the input carried (default: change_type).
    if "value_type" in a and "change_type" not in a:
        out["value_type"] = a.get("value_type") or "specific_value"
    else:
        out["change_type"] = a.get("change_type") or "specific_value"

    if "specific_field_value" in a:
        sfv = a["specific_field_value"]
        # Read returns {value: ...} for scalars and an expanded option
        # object ({id, name, deleted}) for choice fields; write takes the
        # bare scalar / bare option UUID.
        if isinstance(sfv, dict) and "value" in sfv and len(sfv) <= 2:
            out["specific_field_value"] = sfv["value"]
        elif isinstance(sfv, dict) and sfv.get("id"):
            out["specific_field_value"] = sfv["id"]
        elif isinstance(sfv, dict) and (
            "tags_to_add" in sfv or "tags_to_remove" in sfv
        ):
            # Tag fields: reads expand both lists to {id, name, deleted};
            # write takes bare UUID strings in both. Any dict form — even
            # the {id, name} shape the OpenAPI spec documents — 500s.
            out["specific_field_value"] = {
                k: [_unwrap_id(t) or t for t in sfv.get(k) or []]
                for k in ("tags_to_add", "tags_to_remove")
                if k in sfv
            }
        else:
            # A read expands a checkboxes value to [{id, name, deleted}, …].
            if isinstance(sfv, list):
                sfv = [(_unwrap_id(v) or v) if isinstance(v, dict) else v for v in sfv]
            out["specific_field_value"] = _option_labels_to_ids(
                field, sfv, field_object, auto, ctx
            )
    if a.get("context_entity_field") is not None:
        # A field on the triggering record (auto.target_object) — a bare
        # name (no dot) resolves against it, same as field_ref elsewhere.
        # Previously only _unwrap_id ran here, so a dotted 'object.field'
        # ref was sent to the API as a literal string and 400'd ("Must be
        # a valid UUID") instead of resolving.
        out["context_entity_field"] = _resolve_field(
            a["context_entity_field"], auto, ctx
        )

    # Optional reference fields
    if a.get("automation_target_relationship_field") is not None:
        out["automation_target_relationship_field"] = _resolve_field(
            a["automation_target_relationship_field"], auto, ctx
        )
    if a.get("related_object") is not None:
        out["related_object"] = _resolve_object(a["related_object"], ctx)
    if a.get("related_object_field") is not None:
        out["related_object_field"] = _resolve_field(
            a["related_object_field"], auto, ctx
        )
    if a.get("variable") is not None:
        # Wire wants the bare variable name string ({name: …} is rejected
        # with "Not a valid string"); reads return a definition object.
        v = a["variable"]
        out["variable"] = v.get("name") if isinstance(v, dict) else v
    return out


def _field_target(
    a: dict[str, Any],
    auto: AutomationDef,
    ctx: LiveContext,
    field_object: str | None,
) -> tuple[dict[str, Any], Any]:
    """The field a change writes, in write dialect: `field_to_modify` as a
    bare UUID, its `field_resolution` (default overwrite) and its
    `field_value_mappings`. A bare api_name is a field of ``field_object``
    (api_name or UUID). Also returns the field as `_option_labels_to_ids`
    looks it up: as given, or the UUID a bare api_name resolved to."""
    field = a.get("field_to_modify") or a.get("field_ref") or a.get("field")
    out: dict[str, Any] = {}
    name = None if isinstance(field, dict) and field.get("id") else _api_name_of(field)
    if name and "." not in name and field_object:
        field = ctx.field_uuid(field_object, name)
        out["field_to_modify"] = field
    elif field_uuid := _resolve_field(field, auto, ctx):
        out["field_to_modify"] = field_uuid
    out["field_resolution"] = a.get("field_resolution") or "overwrite"
    out["field_value_mappings"] = a.get("field_value_mappings") or []
    return out, field


# Field types whose values are option UUIDs: a change_field_value write, and
# the options an LLM destination may fill. A pipeline's `stage` is a dropdown
# whose options are the stages.
_OPTION_FIELD_TYPES = {
    "dropdown",
    "radio",
    "status",
    "checkboxes",
    "choices",
    "yesnomaybe",
}


def _is_label(value: Any) -> bool:
    # Kizen saves "" as a cleared value and reads it back as a bare "".
    return isinstance(value, str) and value != "" and not is_uuid(value)


def _option_labels_to_ids(
    field: Any,
    value: Any,
    field_object: str | None,
    auto: AutomationDef,
    ctx: LiveContext,
) -> Any:
    """Resolve option labels in a `specific_field_value` to option UUIDs.

    Kizen answers a label with a 500, or saves an automation it then can't
    read (confirmed live 2026-10-30), so an unknown label is refused here.
    UUIDs and read shapes never need the lookup.
    """
    values = value if isinstance(value, list) else [value]
    labels = [v for v in values if _is_label(v)]
    if not labels:
        return value
    # A read's field object carries its type, and a text value reads back as
    # a bare string.
    if isinstance(field, dict) and field.get("field_type") not in (
        None,
        *_OPTION_FIELD_TYPES,
    ):
        return value
    obj_ref, data = _change_field(field, field_object, labels[0], auto, ctx)
    if data.get("field_type") not in _OPTION_FIELD_TYPES:
        return value
    options = data.get("options") or []
    names = ", ".join(str(o.get("name")) for o in options)

    def option_id(v: Any) -> Any:
        if not _is_label(v):
            return v
        match = match_option(options, v)
        if match is not None:
            return match["id"]
        obj = ctx.object_data(obj_ref)
        obj_api = obj.get("api_name") or obj_ref
        fld_api = data.get("name") or data.get("api_name")
        if fld_api == "stage" and obj.get("object_type") == "pipeline":
            raise PlanError(
                f"stage '{v}' isn't a stage of "
                f"'{obj.get('display_name') or obj_api}'. Stages: {names}"
            )
        raise PlanError(
            f"'{v}' isn't an option of '{fld_api}' on '{obj_api}'. Options: {names}"
        )

    if isinstance(value, list):
        return [option_id(v) for v in value]
    return option_id(value)


def _change_field(
    field: Any,
    field_object: str | None,
    label: str,
    auto: AutomationDef,
    ctx: LiveContext,
) -> tuple[str, dict[str, Any]]:
    """(object, live field) for a change whose value holds a label.

    A field given by UUID is looked up by id: `steps get` prints the wire
    shape, and an edit that swaps an option UUID for a label must resolve it
    like a named field does.
    """
    if isinstance(field, str) and not is_uuid(field):
        obj_api, fld_api = _split_field_ref(field, auto)
        return obj_api, ctx.field_data(obj_api, fld_api)
    field_id = _unwrap_id(field)
    if field_id is None and isinstance(field, dict):
        api_name = field.get("name") or field.get("api_name")
        if auto.target_object and api_name:
            return auto.target_object, ctx.field_data(auto.target_object, api_name)
    if not field_object or field_id is None:
        raise PlanError(
            f"'{label}' looks like an option label, but the field is given as a "
            "UUID, so its options can't be looked up. Name the field as "
            '"<object>.<field>", or give the option\'s UUID.'
        )
    data = ctx.field_by_id(field_object, field_id)
    if data is None:
        raise PlanError(
            f"field '{field_id}' isn't a field of "
            f"'{ctx.object_data(field_object).get('api_name') or field_object}'."
        )
    return field_object, data


@honours(
    "automation_target_relationship_fields",
    "relationship_field_ref",
    "relationship_field_id",
    "object_to_modify",
    "fields_to_modify",
    "record_source",
    "record_source_variables",
    # The config row's own id, and the expanded mirror of
    # `record_source_variables`.
    unsent_on_read=("id", "automation_variables"),
)
def _step_modify_related_entities(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Wire dialect confirmed live: the relationship hop(s) from
    target_object to object_to_modify go in `automation_target_relationship_fields`
    (a list — supports multi-hop chains). `relationship_field_ref`/
    `relationship_field_id` (singular) are accepted as a convenience alias for
    a single-hop list and folded in here; each entry accepts an 'object.field'
    ref (resolved like any other field_ref) or a raw field UUID.
    """
    rel_fields_in = list(block.get("automation_target_relationship_fields") or [])
    single = block.get("relationship_field_ref") or block.get("relationship_field_id")
    if single:
        rel_fields_in.append(single)
    object_to_modify = _resolve_object(block.get("object_to_modify"), ctx)
    out: dict[str, Any] = {
        "object_to_modify": object_to_modify,
        "automation_target_relationship_fields": [
            r for r in (_resolve_field(r, auto, ctx) for r in rel_fields_in) if r
        ],
        "fields_to_modify": [
            _change_field_value_action(f, auto, ctx, object_to_modify)
            for f in (block.get("fields_to_modify") or [])
        ],
    }
    if block.get("record_source") is not None:
        out["record_source"] = block["record_source"]
    if block.get("record_source_variables") is not None:
        out["record_source_variables"] = [
            _unwrap_variable_name(v) for v in block["record_source_variables"]
        ]
    return out


@honours(
    "new_entity_name",
    "new_entity_name_html",
    "new_entity_owner_type",
    "new_entity_owner_sub_type",
    "new_entity_stage",
    "new_entity_owner_role",
    "new_entity_owner_variable",
    "new_entity_owner_employees",
    "context_entity_field",
    "target_custom_object",
    "target_object",
    "target_variable",
    "variable_field_resolution",
    "context_entity_field_resolution",
    "automations_to_start",
    "existing_record_found_action",
    "archived_record_found_action",
    "new_entity_owner_resolution",
    "new_entity_stage_resolution",
    "new_entity_fields",
)
def _step_create_related_entity(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """`new_entity_fields` is always sent: a PUT of `[]` clears the live
    list, the way `modify_related_entities`' `fields_to_modify` does. The
    owner and stage resolutions go only when set; a PUT that leaves them
    out keeps them (confirmed live 2026-12-08)."""
    context_field = _resolve_field(block.get("context_entity_field"), auto, ctx)
    target_ref = block.get("target_custom_object") or block.get("target_object")
    target = _resolve_object(target_ref, ctx)
    field_object = _api_name_of(target_ref) or target
    out: dict[str, Any] = {
        "new_entity_name": block.get("new_entity_name"),
        "new_entity_name_html": block.get("new_entity_name_html"),
        "new_entity_owner_type": block.get("new_entity_owner_type"),
        "new_entity_owner_sub_type": block.get("new_entity_owner_sub_type"),
        "new_entity_stage": _unwrap_id(block.get("new_entity_stage")),
        "new_entity_owner_role": block.get("new_entity_owner_role"),
        "new_entity_owner_variable": _unwrap_variable_name(
            block.get("new_entity_owner_variable")
        ),
        "new_entity_owner_employees": [
            _unwrap_id(e) for e in (block.get("new_entity_owner_employees") or []) if e
        ],
        "context_entity_field": context_field,
        "target_custom_object": target,
        "target_variable": _unwrap_variable_name(block.get("target_variable")),
        "variable_field_resolution": block.get(
            "variable_field_resolution", "overwrite"
        ),
        "context_entity_field_resolution": block.get("context_entity_field_resolution")
        or _context_field_resolution(context_field, auto, ctx),
        "automations_to_start": [
            _unwrap_id(a) for a in (block.get("automations_to_start") or []) if a
        ],
        "existing_record_found_action": block.get(
            "existing_record_found_action", "error_do_not_create"
        ),
        "archived_record_found_action": block.get(
            "archived_record_found_action", "overwrite"
        ),
        "new_entity_owner_resolution": block.get("new_entity_owner_resolution"),
        "new_entity_stage_resolution": block.get("new_entity_stage_resolution"),
        "new_entity_fields": [
            _new_entity_field(i, item, auto, ctx, field_object)
            for i, item in enumerate(block.get("new_entity_fields") or [])
        ],
    }
    return {k: v for k, v in out.items() if v is not None}


# What a read's `new_entity_fields` item carries that is never sent back:
# Kizen gives each item a new id on every PUT that sends the list
# (confirmed live 2026-12-08), and `specific_field_value` mirrors the value.
_NEW_ENTITY_FIELD_UNSENT = {"id", "specific_field_value"}
_NEW_ENTITY_FIELD_KEYS = {
    "field_to_modify",
    "field_resolution",
    "value_source",
    "field_value_mappings",
}


def _new_entity_field(
    i: int,
    item: dict[str, Any],
    auto: AutomationDef,
    ctx: LiveContext,
    field_object: str | None,
) -> dict[str, Any]:
    """One `new_entity_fields` item in write dialect. Its value goes in a
    `value_source`; a `specific_value` option label becomes the option's
    UUID, since Kizen saves a label and then 500s reading the automation
    (confirmed live 2026-12-08). `value_datatype` is never sent: Kizen sets
    it from the target field's type, as the UI stores it (12 probes,
    2026-12-08)."""
    stray = set(item) - _NEW_ENTITY_FIELD_KEYS - _NEW_ENTITY_FIELD_UNSENT
    if stray:
        isnt = "isn't an item key" if len(stray) == 1 else "aren't item keys"
        raise PlanError(
            f"new_entity_fields[{i}]: {', '.join(sorted(stray))} {isnt}. "
            f"Item keys: {', '.join(sorted(_NEW_ENTITY_FIELD_KEYS))}"
        )
    if not isinstance(item.get("value_source"), dict):
        raise PlanError(f"new_entity_fields[{i}]: value_source is required")
    out, field = _field_target(item, auto, ctx, field_object)
    source = _value_source(item["value_source"], auto, ctx)
    source.pop("value_datatype", None)
    value = source.get("value")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        source["value"] = str(value)
    elif isinstance(value, str) and source.get("type") == "specific_value":
        source["value"] = _option_labels_to_ids(field, value, field_object, auto, ctx)
    return {**out, "value_source": source}


def _context_field_resolution(
    field_id: str | None, auto: AutomationDef, ctx: LiveContext
) -> str:
    """``add_only`` for a to-many context_entity_field, where ``overwrite``
    unlinks every record already related; ``overwrite`` otherwise."""
    if not field_id or not auto.target_object:
        return "overwrite"
    fields = ctx.object_data(auto.target_object)["fields"]
    field = next((f for f in fields if f.get("id") == field_id), None)
    if field and field.get("relation") and not _is_single_value_relationship(field):
        return "add_only"
    return "overwrite"


@honours(
    "custom_object",
    "filter_type",
    "filter_config",
    "filter_groups",
    "destination_variable",
    "destination_variable_resolution",
)
def _step_search_records(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Searches `custom_object` and writes the result into an array-type
    automation variable. Confirmed live (2026-07-22) against the
    public `/api/docs/schema` `SearchRecordsRequest` shape and a real create:
    unlike most action-block references in this file (which take bare
    UUIDs), `custom_object`/`filter_groups`/`destination_variable` here are
    each a `{"id": uuid}` or `{"name": str}` object (an HTTP 500 resulted
    from sending bare strings, matching the pattern this codebase already
    warns about elsewhere — OpenAPI-documented shapes aren't always what a
    *different* endpoint's bare-scalar convention would suggest).

    `custom_object` here is independent of the automation's own
    target_object (it must be — global automations have none), so
    filter_config/filter_groups resolve against it directly rather than
    against auto.target_object, unlike a condition step.
    """
    var_name = _unwrap_variable_name(block.get("destination_variable"))
    return {
        **_searched_records(block, auto, ctx, "search_records"),
        "destination_variable": {"name": var_name} if var_name else None,
        "destination_variable_resolution": block.get(
            "destination_variable_resolution", "overwrite"
        ),
    }


def _searched_records(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext, step_type: str
) -> dict[str, Any]:
    """The object, filter type, filter and filter groups of a search step
    (`search_records`, `find_single_record`), in write dialect."""
    object_ref = block.get("custom_object")
    object_api = _api_name_of(object_ref)
    object_id = _resolve_object(object_ref, ctx)
    if not object_id:
        raise PlanError(f"{step_type} step requires a resolvable 'custom_object'")
    out: dict[str, Any] = {
        "custom_object": {"id": object_id},
        "filter_type": block.get("filter_type"),
    }
    fc = block.get("filter_config")
    if fc is not None:
        _refuse_merge_fields(fc)
        out["filter_config"] = _render_filter_config(
            fc, object_api or object_id, _declared_variables(auto.steps)
        )
    else:
        out["filter_config"] = None
    groups: list[dict[str, str]] = []
    for g in block.get("filter_groups") or []:
        # Unlike _unwrap_id's usual callers, filter_groups entries are
        # commonly authored by NAME, not id — a bare string here isn't
        # necessarily already a UUID (a live read's expanded {id, name, …}
        # dict is handled the same as elsewhere).
        gid: str | None = None
        name: str | None = None
        if isinstance(g, dict):
            gid = g.get("id")
            name = g.get("name") if not gid else None
        elif isinstance(g, str) and is_uuid(g):
            gid = g
        elif isinstance(g, str):
            name = g
        if not gid and name and object_api:
            gid = ctx.filter_group_uuid(object_api, name)
        if gid:
            groups.append({"id": gid})
    out["filter_groups"] = groups
    return out


@honours(
    "custom_object",
    "filter_type",
    "filter_config",
    "filter_groups",
    "sort_field",
    "sort_direction",
    "when_no_records_found",
    "when_multiple_records_found",
    "destination",
    "conflict_resolution",
)
def _step_find_single_record(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Searches `custom_object` as `search_records` does and writes one
    record to `destination`. `sort_field` goes as a bare UUID (a `{"id"}`
    dict 400s), the destination in value-source dialect (confirmed live
    2026-11-25)."""
    out = _searched_records(block, auto, ctx, "find_single_record")
    out["sort_field"] = _sort_field(block, ctx)
    out["sort_direction"] = block.get("sort_direction")
    for key in (
        "when_no_records_found",
        "when_multiple_records_found",
        "conflict_resolution",
    ):
        if block.get(key) is not None:
            out[key] = block[key]
    destination = block.get("destination")
    out["destination"] = (
        _value_source(destination, auto, ctx) if destination else destination
    )
    return out


def _sort_field(block: dict[str, Any], ctx: LiveContext) -> Any:
    """A find_single_record `sort_field` as a bare UUID: from a read's
    expanded field, a UUID, 'object.field', or an api_name on the searched
    object."""
    ref = block.get("sort_field")
    if isinstance(ref, dict):
        return ref.get("id")
    if not isinstance(ref, str) or is_uuid(ref):
        return ref
    if "." in ref:
        return ctx.field_uuid(*ref.split(".", 1))
    object_api = _api_name_of(block.get("custom_object"))
    if not object_api:
        raise PlanError(
            f"sort_field '{ref}' needs custom_object as an api_name; or give "
            "it as 'object.field' or a UUID"
        )
    return ctx.field_uuid(object_api, ref)


def _value_source(
    source: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """One value source (an extraction step's `input_value_source`, a
    find_single_record `destination`, a call_automation or return_values
    source or destination) in write dialect: bare UUIDs, the variable by
    name, and `field`/`relationship_field` given as 'object.field'
    resolved."""
    (out,) = _normalize_variable_sources([source], auto, ctx)
    for key in ("field", "relationship_field"):
        ref = out.get(key)
        if isinstance(ref, str) and "." in ref:
            obj_api, fld_api = ref.split(".", 1)
            out[key] = ctx.field_uuid(obj_api, fld_api)
    return out


def _refuse_merge_fields(fc: dict[str, Any]) -> None:
    """Refuse a filter spec ``value`` holding a ``{{ … }}`` merge field.
    Condition and search steps store it as text and match nothing
    (confirmed live 2026-10-30 and 2026-11-02). A raw wire filter_config
    passes unchecked."""
    if "all" not in fc and "any" not in fc:
        return

    def has_merge_field(node: Any) -> bool:
        if isinstance(node, list):
            return any(has_merge_field(n) for n in node)
        if not isinstance(node, dict):
            return False
        if "field" in node:
            values = node.get("value")
            values = values if isinstance(values, list) else [values]
            return any(isinstance(v, str) and "{{" in v for v in values)
        return any(has_merge_field(v) for v in node.values())

    if has_merge_field(fc):
        raise PlanError(
            "Kizen doesn't fill merge fields in a filter value; it stores "
            '"{{ … }}" as text and matches nothing. Copy the value into a '
            'string variable and compare with "variable": "<name>" — kizen '
            "docs show filters."
        )


def _api_name_of(value: Any) -> str | None:
    """Best-effort api_name extraction from an object/field-like reference —
    a bare non-UUID string, or a dict's `name`/`api_name` (the convention a
    live read's expanded object uses for its api_name, not display name)."""
    if isinstance(value, str):
        return None if is_uuid(value) else value
    if isinstance(value, dict):
        return value.get("name") or value.get("api_name")
    return None


def _normalize_variable_sources(
    sources: list[Any], auto: AutomationDef, ctx: LiveContext
) -> list[dict[str, Any]]:
    """Normalize variable source items to wire form.

    Read shape includes every possible key with null for the unused ones
    (``value_category``, ``field``, ``relationship_field``, ``variable``) —
    the API rejects those nulls on write ("This field may not be null").
    Reference objects come back expanded; writes take bare UUIDs, and a
    ``variable`` reference takes the plain name string. The wire takes the
    field only as ``field``: a ``field_ref`` or ``field_id`` beside it is a
    400, "field is required" (confirmed live 2026-11-17).
    """
    out: list[dict[str, Any]] = []
    for src in _strip(sources or []):
        if not isinstance(src, dict):
            out.append(src)
            continue
        src = _with_field_id(src, auto, ctx)
        field_id = src.pop("field_id", None)
        if field_id and not src.get("field"):
            src["field"] = field_id
        item: dict[str, Any] = {}
        for k, v in src.items():
            if v is None:
                continue
            if k == "variable":
                item[k] = v.get("name") if isinstance(v, dict) else v
            elif isinstance(v, dict) and v.get("id"):
                item[k] = v["id"]
            elif isinstance(v, dict) and "value" in v:
                # webhook_trigger sources read as {value, label} choice dicts
                item[k] = v["value"]
            elif isinstance(v, list):
                # static entity sources read as lists of expanded record
                # refs; the wire takes bare UUID strings
                item[k] = [
                    x["id"] if isinstance(x, dict) and x.get("id") else x for x in v
                ]
            else:
                item[k] = v
        out.append(item)
    return out


def _variable_step_extras(block: dict[str, Any]) -> dict[str, Any]:
    """Carry through the block-level variable-step options.

    ``array_aggregation_mode`` is REQUIRED (non-null) when the variable is an
    array; other keys (e.g. deduplication) pass through when set. Null values
    are dropped: reads include them, and an explicit null would reset a
    stored ``value_resolution``.
    """
    handled = {"sources", "variable", "is_required"}
    return {k: v for k, v in block.items() if k not in handled and v is not None}


@honours_all
def _step_initialize_variable(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    # The server accepts it here and silently drops it (confirmed live 2026-10-14).
    if block.get("value_resolution") is not None:
        raise PlanError(
            "initialize_variable doesn't take value_resolution — only update_variable does."
        )
    variable = _normalize_variable(block.get("variable"))
    # An entity variable's data_subtype is the object's UUID on the wire; an
    # api_name is a 400 (confirmed live 2026-11-16).
    if isinstance(variable, dict) and variable.get("data_type") == "entity":
        api_name = _api_name_of(variable.get("data_subtype"))
        if api_name:
            variable["data_subtype"] = ctx.object_uuid(api_name)
    return {
        **_variable_step_extras(block),
        "sources": _normalize_variable_sources(block.get("sources") or [], auto, ctx),
        "variable": variable,
        "is_required": block.get("is_required", False),
    }


@honours_all
def _step_update_variable(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    # update_variable.variable must be a plain name string (not a definition dict)
    var = block.get("variable")
    var_name = (
        var
        if isinstance(var, str)
        else (var.get("name") if isinstance(var, dict) else var)
    )
    return {
        **_variable_step_extras(block),
        "sources": _normalize_variable_sources(block.get("sources") or [], auto, ctx),
        "variable": var_name,
        "is_required": block.get("is_required", False),
    }


def _normalize_variable(v: Any) -> Any:
    """Variables are referenced by name in our spec; server accepts a definition obj."""
    if v is None:
        return None
    if isinstance(v, str):
        return {"name": v}
    if isinstance(v, dict):
        # Entity variables read data_subtype as an expanded object; the wire
        # takes the bare object UUID. Unwrap BEFORE stripping — _strip drops
        # nested `id` keys recursively.
        if isinstance(v.get("data_subtype"), dict):
            v = {**v, "data_subtype": v["data_subtype"].get("id")}
        # Strip server-managed fields
        return _strip(v, drop={"id", "created", "deleted"})
    return v


@honours(
    "model_name",
    "prompt",
    "html_prompt",
    "business_plugin_app_id",
    "business_plugin_app",
    "destinations",
    "is_advanced",
    "merge_field_validation",
    "mcp_server",
    "mcp_server_id",
    "run_tools_as",
    "run_tools_as_id",
    "max_sequential_turns",
    "tool_failure_policy",
    "output_format",
    "fallback_model_name",
    "fallback_business_plugin_app_id",
    "fallback_business_plugin_app",
    unsent_on_read=(
        # API-only, and a PUT that leaves it out keeps it (confirmed live
        # 2026-11-25).
        "input_value_source",
        # Read-only; a sent value is ignored (confirmed live 2026-12-08).
        "is_model_deprecated",
    ),
)
def _step_call_llm(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "model_name": block.get("model_name"),
        "prompt": block.get("prompt"),
    }
    # Wire key is business_plugin_app_id (bare UUID). Reads expand it to a
    # full object that includes obfuscated secret values — never echo back.
    bpa_id = block.get("business_plugin_app_id") or _unwrap_id(
        block.get("business_plugin_app")
    )
    if bpa_id:
        out["business_plugin_app_id"] = bpa_id
    if block.get("html_prompt") is not None:
        out["html_prompt"] = block["html_prompt"]
    if block.get("destinations"):
        out["destinations"] = _resolve_llm_destinations(
            block["destinations"], auto, ctx
        )
    if block.get("is_advanced") is not None:
        out["is_advanced"] = block["is_advanced"]
    if block.get("merge_field_validation"):
        out["merge_field_validation"] = block["merge_field_validation"]
    out = {k: v for k, v in out.items() if v is not None}
    # Always sent, null included: a PUT that omits both ids keeps the server
    # and clears the account, a pairing the write itself rejects.
    out["mcp_server_id"] = _tool_ref_uuid(
        "mcp_server",
        block.get("mcp_server_id"),
        block.get("mcp_server"),
        ctx.mcp_server_uuid,
    )
    out["run_tools_as_id"] = _tool_ref_uuid(
        "run_tools_as",
        block.get("run_tools_as_id"),
        block.get("run_tools_as"),
        ctx.service_account_uuid,
    )
    turns = block.get("max_sequential_turns")
    out["max_sequential_turns"] = 25 if turns is None else turns
    out["tool_failure_policy"] = block.get("tool_failure_policy") or "never_fail"
    if "output_format" in block:
        out["output_format"] = block["output_format"]
    return {**out, **_fallback_keys(block)}


def _tool_ref_uuid(
    key: str, id_value: Any, value: Any, resolve: Callable[[str], str]
) -> str | None:
    """A call_llm tool reference as the bare UUID the wire takes. A read's
    expanded object yields its id and a UUID passes through, so translate
    never reaches ``resolve``; any other string is a name to look up."""
    resolved: set[str] = set()
    for v in (id_value, value):
        if isinstance(v, dict):
            v = v.get("id")
        elif v is not None and not is_uuid(v):
            v = resolve(v)
        if v is not None:
            resolved.add(v)
    if len(resolved) > 1:
        raise PlanError(f"set {key} or {key}_id, not both")
    return next(iter(resolved), None)


def _normalize_destinations(destinations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mechanical read→write normalization for LLM/extraction destinations.

    Drops null keys (reads include every possible key as null; writes reject
    them), collapses the expanded ``field`` object to a bare UUID, reduces
    the ``variable`` definition object to its name, and defaults
    ``conflict_resolution`` (stored null on old rows, rejected on write).
    """
    resolved = []
    for dest in destinations:
        d = _strip(dict(dest))
        d = {k: v for k, v in d.items() if v is not None}
        if isinstance(d.get("field"), dict):
            d["field"] = _unwrap_id(d["field"])
        if isinstance(d.get("related_object_field"), dict):
            d["related_object_field"] = _unwrap_id(d["related_object_field"])
        if isinstance(d.get("variable"), dict):
            d["variable"] = d["variable"].get("name")
        if isinstance(d.get("options"), list):
            d["options"] = [_unwrap_id(o) or o for o in d["options"]]
        d.setdefault("conflict_resolution", "overwrite_except_null")
        resolved.append(d)
    return resolved


# `data_type` is declared but never read: the builder sends the fixed value
# (FIXED_DATA_TYPES), and a live read or a spec may still carry the key.
_LLM_FILE_STEP_KEYS = (
    "model_name",
    "prompt",
    "html_prompt",
    "business_plugin_app_id",
    "business_plugin_app",
    "input_field_ref",
    "input_field",
    "input_field_id",
    "file_field",
    "input_value_source",
    "destinations",
    "is_advanced",
    "data_type",
    "merge_field_validation",
    "output_format",
    "fallback_model_name",
    "fallback_business_plugin_app_id",
    "fallback_business_plugin_app",
)
_LLM_FILE_STEP_UNSENT = (
    # Read-only; a sent value is ignored (confirmed live 2026-12-08).
    "is_model_deprecated",
)


@honours(*_LLM_FILE_STEP_KEYS, unsent_on_read=_LLM_FILE_STEP_UNSENT)
def _step_file_content_extraction(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    return _llm_file_step(block, auto, ctx, "file_content_extraction")


@honours(*_LLM_FILE_STEP_KEYS, unsent_on_read=_LLM_FILE_STEP_UNSENT)
def _step_audio_transcription(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    return _llm_file_step(block, auto, ctx, "audio_transcription")


def _llm_file_step(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext, step_type: str
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "model_name": block.get("model_name"),
        "prompt": block.get("prompt"),
    }
    # business_plugin_app_id (wire key) or legacy business_plugin_app dict
    bpa_id = block.get("business_plugin_app_id") or _unwrap_id(
        block.get("business_plugin_app")
    )
    if bpa_id:
        out["business_plugin_app_id"] = bpa_id
    # input_field — wire key is "input_field"; accept field_ref, field_id, or UUID
    input_ref = (
        block.get("input_field_ref")
        or block.get("input_field")
        or block.get("input_field_id")
        or block.get("file_field")
    )
    input_field = None
    if input_ref:
        if isinstance(input_ref, str) and "." in input_ref:
            obj_api, fld_api = input_ref.split(".", 1)
            input_field = ctx.field_uuid(obj_api, fld_api)
        else:
            input_field = _resolve_field(input_ref, auto, ctx) or input_ref
    # Same wire conventions as variable sources: bare UUIDs, variable by name.
    source = None
    if block.get("input_value_source"):
        source = _value_source(block["input_value_source"], auto, ctx)
    # Kizen takes exactly one of the two, and every read mirrors input_field
    # into a context_entity_field source. Collapse the mirror, so a re-save
    # sends what was written.
    if input_field and source:
        if (
            source.get("type") != "context_entity_field"
            or source.get("field") != input_field
        ):
            raise PlanError(
                "set input_field_ref or input_value_source, not both — Kizen "
                "accepts only one."
            )
        source = None
    if not input_field and not source:
        raise PlanError(
            "needs an input — set input_field_ref (a file field on the target "
            "record) or input_value_source (a related record's field, or a "
            "variable)."
        )
    out["input_field"] = input_field
    out["input_value_source"] = source
    if block.get("html_prompt") is not None:
        out["html_prompt"] = block["html_prompt"]
    if block.get("merge_field_validation"):
        out["merge_field_validation"] = block["merge_field_validation"]
    if block.get("destinations"):
        out["destinations"] = _resolve_llm_destinations(
            block["destinations"], auto, ctx
        )
    if block.get("is_advanced") is not None:
        out["is_advanced"] = block["is_advanced"]
    out["data_type"] = FIXED_DATA_TYPES[step_type]
    out = {k: v for k, v in out.items() if v is not None}
    if "output_format" in block:
        out["output_format"] = block["output_format"]
    return {**out, **_fallback_keys(block)}


def _resolve_llm_destinations(
    destinations: list[dict[str, Any]],
    auto: AutomationDef,
    ctx: LiveContext,
) -> list[dict[str, Any]]:
    """Resolve field_refs to UUIDs and auto-populate options for choice fields.

    Shared by call_llm, file_content_extraction, and audio_transcription —
    all three take the same `destinations` shape.

    Two destination shapes, confirmed live 2026-07-27 (see reference.md "LLM
    destinations: related-object writes"):
    - Same-object: `field_ref`/`field` (or `variable`) names the destination
      directly on `target_object`.
    - Related-object: `related_object_field` names the destination field on
      the related record (dotted ref or UUID); `field` is then repurposed by
      the wire as the *relationship hop* — the field on `target_object`
      pointing at that related object — not the destination. The hop can
      come from `relationship_field_ref`/`relationship_field_id`, from a
      caller-supplied `field_ref`/`field`, or be auto-detected when exactly
      one relationship field between `target_object` and the destination's
      object exists.
    """
    resolved = []
    for dest in _normalize_destinations(destinations):
        d = dest
        ref = d.pop("field_ref", None)
        hop_ref = d.pop("relationship_field_ref", None) or d.pop(
            "relationship_field_id", None
        )

        related_ref = d.get("related_object_field")
        dest_obj_api: str | None = None
        dest_fld_api: str | None = None
        if (
            isinstance(related_ref, str)
            and not is_uuid(related_ref)
            and "." in related_ref
        ):
            dest_obj_api, dest_fld_api = related_ref.split(".", 1)
            d["related_object_field"] = ctx.field_uuid(dest_obj_api, dest_fld_api)

        if d.get("related_object_field") is not None:
            # Related-object write: `field` is the relationship hop, not the
            # destination. Resolve whichever of relationship_field_ref/
            # field_ref/field the caller gave; fall back to auto-detection.
            hop = hop_ref or ref or d.get("field")
            hop_uuid = _resolve_field(hop, auto, ctx) if hop else None
            if not hop_uuid and dest_obj_api and auto.target_object:
                hop_uuid = ctx.find_relationship_field(auto.target_object, dest_obj_api)
            if not hop_uuid:
                raise PlanError(
                    "LLM destination writes to related_object_field "
                    f"'{related_ref}' but no relationship hop was given and "
                    f"none could be auto-detected between '{auto.target_object}' "
                    f"and '{dest_obj_api or '?'}' (zero or more than one "
                    "relationship field candidate). Set relationship_field_ref "
                    "(or relationship_field_id) naming the field on "
                    f"'{auto.target_object}' that points at the related object."
                )
            d["field"] = hop_uuid
            if not d.get("options") and dest_obj_api and dest_fld_api:
                fdata = ctx.field_data(dest_obj_api, dest_fld_api)
                if fdata.get("field_type") in _OPTION_FIELD_TYPES:
                    d["options"] = [
                        o["id"] for o in (fdata.get("options") or []) if o.get("id")
                    ]
        elif ref and "." in ref and not d.get("field"):
            # Same-object write: field_ref names the destination directly.
            obj_api, fld_api = ref.split(".", 1)
            d["field"] = ctx.field_uuid(obj_api, fld_api)
            # Auto-populate options for choice-type fields when not already set
            if not d.get("options"):
                fdata = ctx.field_data(obj_api, fld_api)
                if fdata.get("field_type") in _OPTION_FIELD_TYPES:
                    d["options"] = [
                        o["id"] for o in (fdata.get("options") or []) if o.get("id")
                    ]
        # Apply sensible defaults for keys the caller may have omitted
        d.setdefault("options", [])
        d.setdefault("is_required", False)
        d.setdefault("confidence_threshold", 0.7)
        resolved.append(d)
    return resolved


@honours(
    "activity_type",
    "activity_type_id",
    "schedule",
    "notifications",
    "assigned_to",
    "association_configs",
    "note",
    "html_note",
    "target_variable",
    "variable_field_resolution",
)
def _step_schedule_activity(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    activity_id = _resolve_activity_type(
        block.get("activity_type") or block.get("activity_type_id"), ctx
    )
    if activity_id:
        # Wire key is activity_type_id (UUID string), not activity_type
        out["activity_type_id"] = activity_id
    schedule = block.get("schedule")
    if schedule:
        # Drop null sub-fields — API rejects null for with_delay / on_or_around_date
        out["schedule"] = {k: v for k, v in schedule.items() if v is not None}
        on_date = out["schedule"].get("on_or_around_date")
        if isinstance(on_date, dict):
            out["schedule"]["on_or_around_date"] = _with_field_id(on_date, auto, ctx)
    if block.get("notifications") is not None:
        out["notifications"] = block["notifications"]
    if block.get("assigned_to"):
        out["assigned_to"] = _normalize_assigned_to(block["assigned_to"], auto, ctx)
    if block.get("association_configs") is not None:
        out["association_configs"] = [
            _normalize_association_config(a, auto, ctx, n)
            for n, a in enumerate(block["association_configs"], 1)
        ]
    for key in ("note", "html_note"):
        if block.get(key) is not None:
            out[key] = block[key]
    if block.get("target_variable") is not None:
        out["target_variable"] = _unwrap_variable_name(block["target_variable"])
    if block.get("variable_field_resolution") is not None:
        out["variable_field_resolution"] = block["variable_field_resolution"]
    return out


def _normalize_association_config(
    a: dict[str, Any], auto: AutomationDef, ctx: LiveContext, n: int
) -> dict[str, Any]:
    """One entry of schedule_activity's `association_configs` — per-object
    record linkage for activity types associated with more than one custom
    object. Confirmed against the public `/api/docs/schema`
    `ScheduleActivityAssociationConfigRequest` and a live create
    (2026-07-22): the write dialect is entirely different from what a live
    READ returns (and from the ticket's own guess at this shape) — flat
    `custom_object_id`/`relationship_field_id`/`automation_variable_name`
    keys (not nested `custom_object: {id}` / `relationship_field` /
    `automation_variable`), and `association_source` values `related_field`/
    `record_variable`/`variable_related_field` (not `relationship_field`/
    `automation_variable` — those 400 with "not a valid choice").

    Accepts three shapes: the friendly author shape (`object`/`source`/
    `relationship_field_ref`/`automation_variable`), a live read's raw wire
    dict (`custom_object`/`association_source`/`relationship_field`/
    `automation_variable`), or the write shape `steps get` prints
    (`custom_object_id`/`association_source`/`relationship_field_id`/
    `automation_variable_name`). `n` is the entry's 1-based position.
    """
    object_ref = a.get("custom_object") or a.get("object") or a.get("custom_object_id")
    object_id = _resolve_object(object_ref, ctx)
    if not object_id:
        raise PlanError(
            f"schedule_activity association_configs entry {n} names no object: "
            "set 'object' to the associated object's api_name, or "
            "'custom_object_id' to its UUID."
        )
    out: dict[str, Any] = {
        "custom_object_id": object_id,
        "association_source": a.get("association_source") or a.get("source") or "none",
    }
    rel_field = (
        a.get("relationship_field")
        or a.get("relationship_field_id")
        or a.get("relationship_field_ref")
    )
    rel_field_id = _resolve_field(rel_field, auto, ctx) if rel_field else None
    if rel_field_id:
        out["relationship_field_id"] = rel_field_id
    var = a.get("automation_variable") or a.get("automation_variable_name")
    var_name = _unwrap_variable_name(var) if var else None
    if var_name:
        out["automation_variable_name"] = var_name
    return out


def _normalize_assigned_to(
    at: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """schedule_activity's assignment selector — confirmed against the
    public `/api/docs/schema` `ScheduleActivityAssignmentRequest`, which
    backs all 11 "Assign To" options in the UI (round_robin_all/_role/
    _team_members, owner, team_member, team_selector_field, last_active(_role),
    specific_role, team_member_from_variable, role_from_variable — every
    value of `AssignmentTypeEnum`). Two write-dialect fixes, both same-shaped
    "reads expand, writes take a bare/ided form" quirks:

    - `role_id`/`employee_id`/`employee_ids`/`field_id` (a live 400 from
      a customer sandbox — ticket 20260722-153607 — caught this builder
      emitting bare `role`/`employee`/`field` instead, the same *_id dialect
      `_team_member_selector` already uses for assign_team_member/
      notify_member_via_email).
    - `variable` (used by the two "from Variable" options) must be an
      `{"id"|"name": ...}` object per `VariableRequest` — NOT the bare name
      string this codebase's other variable references use (e.g.
      _unwrap_variable_name's callers) or a live read's expanded definition
      dict. Caught by inspection while confirming the *_id fix above, not by
      a reported ticket — unlike assign_team_member's own selector (a
      different, smaller `AssignTeamMemberWriteTypeEnum` with no
      variable-based options at all), so `_team_member_selector` doesn't
      need this.
    """
    at = _with_field_id(at, auto, ctx)
    out: dict[str, Any] = {
        # schedule_activity's wire key is assignment_type; assign_team_member
        # and notify_member_via_email use "type" for the same selector, so
        # accept either spelling here.
        "assignment_type": at.get("assignment_type") or at.get("type"),
    }
    var_name = _unwrap_variable_name(at.get("variable"))
    if var_name:
        out["variable"] = {"name": var_name}
    for read_key, write_key in (
        ("role", "role_id"),
        ("employee", "employee_id"),
        ("field", "field_id"),
    ):
        val = at.get(write_key) or at.get(read_key)
        if val:
            out[write_key] = _unwrap_id(val) or val
    emps = at.get("employee_ids") or at.get("employees") or []
    ids = [_unwrap_id(e) or e for e in emps if e]
    if ids:
        out["employee_ids"] = ids
    return {k: v for k, v in out.items() if v is not None}


def _send_to_contact_field(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> str | None:
    """The recipient's relationship field as a UUID. Without it the server
    500s, so a missing one names the candidates instead."""
    ref = block.get("send_to_contact_field")
    if ref is not None:
        return _resolve_field(ref, auto, ctx)
    if not auto.target_object:
        # A live read (translate has no target object): keep what it stored
        # rather than block show and the steps verbs on the automation.
        return None
    candidates = [
        f["api_name"]
        for f in ctx.object_data(auto.target_object)["fields"]
        if "client_client"
        in (
            f.get("relation_target"),
            (f.get("relation") or {}).get("related_object_object_name"),
        )
    ]
    raise PlanError(
        "send_to_contact_field is required: the relationship field that "
        f"points at the contact. Candidates on {auto.target_object}: "
        f"{', '.join(candidates) or 'none'}."
    )


@honours("send_to_contact_field", "send_from_owner", "email", "cc_team_member")
def _step_send_related_contact_email(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Reads expand send_to_contact_field (field object) and email (full
    message resource); writes take the bare field UUID and an {id}
    association."""
    out: dict[str, Any] = {
        "send_to_contact_field": _send_to_contact_field(block, auto, ctx)
    }
    if block.get("send_from_owner") is not None:
        out["send_from_owner"] = block["send_from_owner"]
    email = block.get("email")
    if isinstance(email, str):
        out["email"] = {"id": email}
    elif isinstance(email, dict) and email.get("id"):
        out["email"] = {"id": email["id"]}
    cc = block.get("cc_team_member")
    if isinstance(cc, dict):
        out["cc_team_member"] = _team_member_selector(cc, auto, ctx)
    return out


@honours_all
def _step_send_related_contact_text(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    # The model's old names for send_to_contact_field.
    aliases = ("relationship_field_ref", "relationship_field_id")
    if block.get("send_to_contact_field") is None:
        alias = next((block[a] for a in aliases if block.get(a)), None)
        block = {**block, "send_to_contact_field": alias}
    out: dict[str, Any] = {
        "send_to_contact_field": _send_to_contact_field(block, auto, ctx)
    }
    text = block.get("text")
    if isinstance(text, str):
        out["text"] = {"id": text}
    elif isinstance(text, dict) and text.get("id"):
        out["text"] = {"id": text["id"]}
    for k, v in block.items():
        if k in ("send_to_contact_field", "text", *aliases) or v is None:
            continue
        if not isinstance(v, (dict, list)):
            out[k] = v
    return out


# A read flattens the message resource that `id` points at into the block.
# The write carries only the `id`, and the message keeps its own content.
@honours(
    "team_member",
    "cc_team_member",
    "id",
    "email_template_id",
    "email_template",
    unsent_on_read=(
        "created",
        "name",
        "subject",
        "content",
        "craft_json",
        "base_message_id",
        "from_name_type",
        "custom_from_name",
        "sender_type",
        "sender_role",
        "sender_team_member",
        "external_account",
    ),
)
def _step_notify_member_via_email(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Native team-member email notification (owner or another
    team_selector field), as opposed to send_related_contact_email which
    only targets Contact-type relationship fields.

    Wire dialect confirmed against the live OpenAPI schema
    (`WriteActionNotifyMemberViaEmailRequest`): no inline subject/body — the
    email content lives entirely on a referenced message resource, pointed
    to by the bare `id` field (not nested like send_related_contact_email's
    `email: {id}`).
    """
    out: dict[str, Any] = {}
    for key in ("team_member", "cc_team_member"):
        if isinstance(block.get(key), dict):
            out[key] = _email_recipient(_team_member_selector(block[key], auto, ctx))
    message_id = (
        block.get("id")
        or block.get("email_template_id")
        or _unwrap_id(block.get("email_template"))
    )
    if message_id:
        out["id"] = message_id
    return out


def _email_recipient(selector: dict[str, Any]) -> dict[str, Any]:
    """An email step names one team member as `employees`. It refuses the
    text step's `employee` (confirmed live 2026-11-16), so that is sent as
    `employees` with the one id."""
    if selector.get("type") != "employee":
        return selector
    out = {k: v for k, v in selector.items() if k != "employee_id"}
    ids = [*selector.get("employee_ids", []), selector.get("employee_id")]
    out |= {"type": "employees", "employee_ids": [i for i in ids if i]}
    return out


def _text_html(
    text: Any, given: Any, ctx: LiveContext | None, target_object: str | None = None
) -> Any:
    """The HTML side of a step text or webhook header, which the builder's
    editor opens and a UI save writes back (confirmed live 2026-11-25):
    ``given`` while it says what ``text`` says, so builder formatting
    survives a round trip, else ``text`` rendered, so a cleared text clears
    it. With no plain text and no ``given``, ``given``."""
    if not isinstance(text, str) or (not text and not given):
        return given
    if isinstance(given, str) and merge_fields.same_text(text, given):
        return given
    if ctx is None:
        return merge_fields.render_html(text)
    resolve_label, resolve_objectname = _merge_field_resolvers(target_object, ctx)
    return merge_fields.render_html(
        text, resolve_label=resolve_label, resolve_objectname=resolve_objectname
    )


def _render_text_html(
    step_type: str, block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> None:
    """Fill in the HTML side of each text the step carries
    (`merge_fields.TEXT_SITES`). A static source counts only as a string;
    a `schedule_activity` note already HTML is left as written."""
    from kizen_builder.tools.automation_check import _dig

    for site in merge_fields.TEXT_SITES:
        if site.step_type != step_type:
            continue
        parent, _, text_key = site.text.partition(".")[2].rpartition(".")
        html_key = site.html.rpartition(".")[2]
        holders = [v for _, v in _dig(block, parent)] if parent else [block]
        for holder in holders:
            text = holder.get(text_key)
            if not isinstance(text, str) or (
                "source_type" in holder
                and (holder["source_type"], holder.get("source_subtype"))
                != ("static", "string")
            ):
                continue
            if html_key == text_key:
                if not text.startswith("<p"):
                    holder[text_key] = _text_html(text, None, ctx, auto.target_object)
                continue
            html_text = _text_html(text, holder.get(html_key), ctx, auto.target_object)
            if html_text is not None:
                holder[html_key] = html_text


def _merge_field_resolvers(
    target_object: str | None, ctx: LiveContext
) -> tuple[merge_fields.ResolveLabel, merge_fields.ResolveObjectName]:
    """The label/objectname resolvers `merge_fields.render` needs for one
    automation payload build, backed by this plan call's `LiveContext`.

    ``entity_record``/``custom_objects`` (the reserved pseudo-tokens for "the
    triggering record" and "the automation's own target_object"), and
    ``contacts``/``contact`` on Contacts, resolve against the automation's
    `target_object` (`merge_fields.record_namespaces`); an ``integration_secret`` is
    labelled with the secret's description; any other namespace outside
    `merge_fields.RESERVED_NAMESPACES` is treated as a real custom object's
    own api_name and resolved against itself. Neither resolver attempts a
    relationship-hop field path (more than one segment past the namespace,
    e.g. ``primary_document_record.id``) — `LiveContext.field_data` only
    resolves a single field api_name on one object, so a hop falls through to
    `merge_fields`'s own title-cased fallback rather than crashing or, worse,
    resolving the wrong field.
    """

    own_record = merge_fields.record_namespaces(target_object)
    reserved = merge_fields.RESERVED_NAMESPACES | own_record

    def resolve_label(namespace: str, field_path: str) -> str | None:
        if namespace == "integration_secret":
            return ctx.integration_secret_description(field_path)
        if namespace not in reserved:
            # An unknown object fails the plan; an unknown field on a real
            # one falls back to the title-cased label below.
            try:
                ctx.object_data(namespace)
            except PlanError as e:
                raise PlanError(
                    f"merge field '{{{{ {namespace}.{field_path} }}}}': no object "
                    f"'{namespace}' in '{ctx.env}'. A merge field starts with a "
                    "merge-field namespace (entity_record, custom_objects, …) or "
                    "an object's api_name; kizen objects list shows them."
                ) from e
        if "." in field_path:
            return None
        if namespace in own_record:
            object_api_name = target_object
        elif namespace not in reserved:
            object_api_name = namespace
        else:
            return None
        if not object_api_name:
            return None
        try:
            data = ctx.field_data(object_api_name, field_path)
        except PlanError:
            return None
        return data.get("display_name") or field_path

    def resolve_objectname(namespace: str) -> str | None:
        if namespace in reserved:
            return None
        # resolve_label has already refused an unknown object.
        return ctx.object_data(namespace).get("display_name")

    return resolve_label, resolve_objectname


# `id`, `name` and `created` describe the message resource the server
# keeps for the step; the write sends its content inline instead.
@honours(
    "team_member",
    "content",
    "html_content",
    "base_message_id",
    "message_template_id",
    unsent_on_read=("id", "name", "created"),
)
def _step_notify_member_via_text(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """Native team-member text notification — see _step_notify_member_via_email.

    Wire dialect confirmed against the live OpenAPI schema
    (`ActionNotifyMemberViaTextRequest`): `content`/`html_content` inline,
    optional `base_message_id` to base it on an existing message resource.
    """
    out: dict[str, Any] = {}
    team_member = block.get("team_member")
    if isinstance(team_member, dict):
        out["team_member"] = _team_member_selector(team_member, auto, ctx)
    for key in ("content", "html_content"):
        if block.get(key) is not None:
            out[key] = block[key]
    base_id = block.get("base_message_id") or block.get("message_template_id")
    if base_id:
        out["base_message_id"] = base_id
    return out


@honours(
    "type",
    "subtype",
    "field",
    "field_id",
    "variable",
    "simple_builder_arguments",
)
def _step_math_operator(
    block: dict[str, Any], _auto: AutomationDef, _ctx: LiveContext
) -> dict[str, Any]:
    """Wire dialect: field_id (bare UUID, reads expand `field`), variable as
    {name} (ids crash other variable writes — match by name), builder
    argument items with null keys dropped."""
    out: dict[str, Any] = {
        "type": block.get("type"),
        "subtype": block.get("subtype"),
    }
    field = block.get("field") or block.get("field_id")
    field_id = _unwrap_id(field)
    if field_id:
        out["field_id"] = field_id
    var = block.get("variable")
    if isinstance(var, dict) and var.get("name"):
        out["variable"] = {"name": var["name"]}
    elif isinstance(var, str):
        out["variable"] = {"name": var}
    args = []
    for a in block.get("simple_builder_arguments") or []:
        item = {k: v for k, v in _strip(a).items() if v is not None}
        f = item.pop("field", None) or item.pop("field_id", None)
        f_id = _unwrap_id(f)
        if f_id:
            item["field_id"] = f_id
        v = item.get("variable")
        if isinstance(v, dict) and v.get("name"):
            item["variable"] = {"name": v["name"]}
        elif isinstance(v, str):
            item["variable"] = {"name": v}
        args.append(item)
    out["simple_builder_arguments"] = args
    return {k: v for k, v in out.items() if v is not None}


# --- code_step (already validated against live API) ------------------------


@honours("script", "runtime", "inputs", "outputs", "secrets")
def _step_code_step(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    return {
        "script": block.get("script", ""),
        "runtime": block.get("runtime", "python-3-13"),
        "inputs": [_code_input(i, auto, ctx) for i in (block.get("inputs") or [])],
        "outputs": [_code_output(o, auto, ctx) for o in (block.get("outputs") or [])],
        "secrets": _secret_names(block.get("secrets")),
    }


@honours(
    "plugin_app_api_name",
    "action_step_api_name",
    "notify_plugin_developer_on_failure",
    "inputs",
    "outputs",
    "secrets",
    "preview_user_id",
    # Read-only: the preview owner expanded, the UI's warning when that
    # preview is gone, and the install's manifest entry for this step.
    unsent_on_read=(
        "preview_user",
        "preview_missing_message",
        "automation_action_config",
    ),
)
def _step_plugin_code_step(
    block: dict[str, Any], auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    where = "plugin_code_step"
    return {
        "plugin_app_api_name": block.get("plugin_app_api_name"),
        "action_step_api_name": block.get("action_step_api_name"),
        "notify_plugin_developer_on_failure": (
            block.get("notify_plugin_developer_on_failure") or False
        ),
        # Always sent, null included, so a spec's null unpins the step.
        "preview_user_id": block.get("preview_user_id"),
        "secrets": _secret_names(block.get("secrets")),
        "inputs": [_code_input(i, auto, ctx, where) for i in block.get("inputs") or []],
        "outputs": [
            _code_output(o, auto, ctx, where) for o in block.get("outputs") or []
        ],
    }


def _secret_names(secrets: list[Any] | None) -> list[dict[str, Any]]:
    """Secrets as `[{name}]`, from bare names, spec dicts or expanded reads.
    A step still reads a secret deleted from the business, as `deleted: true`,
    but naming it in a write is a 400, "Object does not exist." (confirmed
    live 2026-12-22), so it's dropped, with a warning
    (`translate.dropped_secret_warnings`). A recreated one is no longer marked
    deleted here (`mark_recreated_secrets`)."""
    return [
        {"name": s.get("name") if isinstance(s, dict) else s}
        for s in (secrets or [])
        if not (isinstance(s, dict) and s.get("deleted"))
    ]


def _code_input(
    inp: dict[str, Any],
    auto: AutomationDef,
    ctx: LiveContext,
    where: str = "code_step",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": inp["name"],
        "input_type": inp.get("input_type", "field"),
    }
    it = out["input_type"]
    if it == "field":
        field_uuid = (
            inp.get("field_id")
            or _resolve_field(inp.get("field"), auto, ctx)
            or (
                _resolve_field_ref(inp["field_ref"], auto, ctx)
                if inp.get("field_ref")
                else None
            )
        )
        if not field_uuid:
            raise PlanError(
                f"{where} input '{inp['name']}' is type 'field' but has no field/field_ref/field_id"
            )
        out["field"] = {"id": field_uuid}
    elif it == "variable":
        v = inp.get("variable")
        name = (
            v.get("name")
            if isinstance(v, dict)
            else (v if isinstance(v, str) else inp.get("variable_name"))
        )
        if not name:
            raise PlanError(
                f"{where} input '{inp['name']}' is type 'variable' but has no variable_name"
            )
        out["variable"] = {"name": name}
    elif it == "static_value":
        sv = inp.get("static_value")
        if isinstance(sv, dict):
            out["static_value"] = {
                "value": sv.get("value"),
                "entity_record": sv.get("entity_record"),
                "employee": sv.get("employee"),
            }
        else:
            out["static_value"] = {"value": sv, "entity_record": None, "employee": None}
    elif it == "related_field":
        out |= _related_field_binding(inp, f"{where} input", auto, ctx)
    elif it == "entity_variable_field":
        out |= _record_variable_binding(inp, f"{where} input", auto, ctx)
    elif it != "business_plugin_config":
        raise _unread_binding(f"{where} input", inp["name"], "input_type", it)
    if inp.get("data_type"):
        out["data_type"] = inp["data_type"]
    if inp.get("is_list") is not None:
        out["is_list"] = inp["is_list"]
    return out


def _code_output(
    o: dict[str, Any],
    auto: AutomationDef,
    ctx: LiveContext,
    where: str = "code_step",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": o["name"],
        "output_type": o.get("output_type", "field"),
    }
    ot = out["output_type"]
    if ot == "field":
        field_uuid = (
            o.get("field_id")
            or _resolve_field(o.get("field"), auto, ctx)
            or (
                _resolve_field_ref(o["field_ref"], auto, ctx)
                if o.get("field_ref")
                else None
            )
        )
        if not field_uuid:
            raise PlanError(
                f"{where} output '{o['name']}' is type 'field' but has no field/field_ref/field_id"
            )
        out["field"] = {"id": field_uuid}
    elif ot == "variable":
        v = o.get("variable")
        name = (
            v.get("name")
            if isinstance(v, dict)
            else (v if isinstance(v, str) else o.get("variable_name"))
        )
        if not name:
            raise PlanError(
                f"{where} output '{o['name']}' is type 'variable' but has no variable_name"
            )
        out["variable"] = {"name": name}
    elif ot == "related_field":
        out |= _related_field_binding(o, f"{where} output", auto, ctx)
    else:
        raise _unread_binding(f"{where} output", o["name"], "output_type", ot)
    if o.get("conflict_resolution"):
        out["conflict_resolution"] = o["conflict_resolution"]
    if o.get("create_missing_option") is not None:
        out["create_missing_option"] = o["create_missing_option"]
    if o.get("data_type"):
        out["data_type"] = o["data_type"]
    if o.get("is_list") is not None:
        out["is_list"] = o["is_list"]
    return out


def _unread_binding(what: str, name: str, key: str, value: Any) -> PlanError:
    end = "source" if key == "input_type" else "destination"
    return PlanError(
        f"{what} '{name}' has {key} '{value}', which the CLI doesn't read, so "
        f"its {end} would be lost"
    )


def _related_field_binding(
    item: dict[str, Any], what: str, auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """The wire ``field`` and ``related_field`` of a code-step input or
    output of type ``related_field``. ``field`` is the relationship field on
    the automation's object, given as for a ``field`` input (``field_id``,
    ``field`` or ``field_ref``); ``related_field`` is the field on the
    related object, as an id or an ``object.field`` ref."""
    fld_id = (
        item.get("field_id")
        or _resolve_field(item.get("field"), auto, ctx)
        or (
            _resolve_field_ref(item["field_ref"], auto, ctx)
            if item.get("field_ref")
            else None
        )
    )
    if not fld_id:
        raise PlanError(
            f"{what} '{item['name']}' is type 'related_field' but has no "
            "`field` (the relationship field on the automation's object)"
        )
    rf_id = _unwrap_id(item.get("related_field")) or item.get("related_field_ref")
    if not rf_id:
        raise PlanError(
            f"{what} '{item['name']}' is type 'related_field' but has no "
            "`related_field` (the field on the related object)"
        )
    if not is_uuid(rf_id) and "." in rf_id:
        rf_id = ctx.field_uuid(*rf_id.split(".", 1))
    elif not is_uuid(rf_id) and rf_id == item.get("related_field_ref"):
        # A bare name: which object it is on depends on the hop.
        raise PlanError(
            f"{what} '{item['name']}': related_field_ref '{rf_id}' must be "
            "`object.field` or a field UUID"
        )
    return {"field": {"id": fld_id}, "related_field": {"id": rf_id}}


def _record_variable_binding(
    inp: dict[str, Any], what: str, auto: AutomationDef, ctx: LiveContext
) -> dict[str, Any]:
    """The wire ``variable`` and ``field`` of an ``entity_variable_field``
    input. A field name is looked up on the variable's object."""
    what = f"{what} '{inp['name']}'"
    name = _unwrap_variable_name(inp.get("variable")) or inp.get("variable_name")
    ref = inp.get("field_id") or _unwrap_id(inp.get("field")) or inp.get("field_ref")
    if not name or not ref:
        raise PlanError(
            f"{what} is type 'entity_variable_field' and needs both "
            "variable_name and field_ref"
        )
    if not is_uuid(ref):
        problem = _record_variable_problem(name, auto)
        if problem:
            raise PlanError(f"{what}: {problem}")
        subtype = _declared_variables(auto.steps)[name]["data_subtype"]
        if not subtype:
            raise PlanError(
                f"{what}: variable '{name}' has no object; set its data_subtype"
            )
        obj, _, field = ref.rpartition(".")
        if obj and _resolve_object(obj, ctx) != _resolve_object(subtype, ctx):
            raise PlanError(
                f"{what}: field_ref '{ref}' isn't on the object variable '{name}' holds"
            )
        if not obj:
            obj = ctx.object_data(subtype).get("api_name") or subtype
        try:
            ref = ctx.field_uuid(obj, field)
        except PlanError as e:
            raise PlanError(f"{what}: {e}") from e
    return {"variable": {"name": name}, "field": {"id": ref}}


def _record_variable_problem(name: str, auto: AutomationDef) -> str | None:
    """Why variable ``name`` has no fields to read, or None. Kizen 400s each
    (confirmed live 2026-12-22)."""
    declared = _declared_variables(auto.steps).get(name)
    if declared is None:
        return f"variable '{name}' isn't declared by an initialize_variable step"
    if declared["data_type"] != "entity" or declared["is_array"]:
        kind = f"{declared['data_type']}{' array' if declared['is_array'] else ''}"
        return f"variable '{name}' must hold one record; it is declared as {kind}"
    return None


def _date_field_finding(
    block: dict[str, Any] | None,
    auto: AutomationDef,
    ctx: LiveContext,
    *,
    path: str,
    fix: str,
    step: str | None = None,
) -> Finding | None:
    """A finding when a built ``on_or_around_date`` block (trigger or
    schedule) uses ``on_day_and_time`` on a field that isn't a datetime.
    The server 400s it with "Field must be datetime when date_offset is
    on_day_and_time" (confirmed live 2026-11-17)."""
    if not block or block.get("date_offset") != "on_day_and_time":
        return None
    field_id = _unwrap_id(block.get("field_id"))
    if not auto.target_object or not isinstance(field_id, str):
        return None
    try:
        field = ctx.field_by_id(auto.target_object, field_id)
    except (PlanError, KizenAPIError):
        return None  # can't read the object: leave it to the server
    if not field or field.get("field_type") == "datetime":
        return None
    name = field.get("api_name") or field.get("name")
    return Finding(
        f"on_day_and_time needs a datetime field; '{name}' is "
        f"{field.get('field_type')}. Use {fix}, or a datetime field.",
        path=path,
        step=step,
        got=name,
        hint=f"kizen objects get {auto.target_object}",
    )


def _to_many_related_field_findings(
    step_type: str,
    key: str,
    block: dict[str, Any],
    auto: AutomationDef,
    ctx: LiveContext,
) -> list[Finding]:
    """A finding per built ``related_field`` input or output whose ``field``
    is a to-many relationship on ``target_object``. The server 400s it with
    "The field must not allow multiple values for type 'related_field'"
    (confirmed live 2026-11-16)."""
    if not auto.target_object:
        return []
    try:
        fields = ctx.object_data(auto.target_object)["fields"]
    except PlanError:
        return []  # can't read the object: leave it to the server
    by_id = {f.get("id"): f for f in fields}
    block_field = _block_field_for(step_type)
    out: list[Finding] = []
    for side, kind in (("inputs", "input_type"), ("outputs", "output_type")):
        for i, item in enumerate(block.get(side) or []):
            if item.get(kind) != "related_field":
                continue
            hop = by_id.get(_unwrap_id(item.get("field")))
            if not hop or not hop.get("relation") or _is_single_value_relationship(hop):
                continue
            name = hop.get("api_name")
            if side == "inputs":
                fix = (
                    f"Read the related records with input_type 'field' on "
                    f"'{name}', data_type 'entity' and is_list true."
                )
            else:
                fix = "Update the related records with a modify_related_entities step."
            out.append(
                Finding(
                    f"'{name}' is a to-many relationship "
                    f"({hop['relation'].get('cardinality')}); related_field "
                    f"needs a single-value one. {fix}",
                    path=f"{block_field}.{side}[{i}].field",
                    step=key,
                    got=name,
                    hint=f"kizen objects get {auto.target_object}",
                )
            )
    return out


# --- Step dispatch ---------------------------------------------------------


_STEP_BUILDERS: dict[str, Any] = {
    "condition": _step_condition,
    "delay": _step_delay,
    "goal": _step_goal,
    "loop": _step_loop,
    "stop_execution": _step_stop_execution,
    "code_step": _step_code_step,
    "plugin_code_step": _step_plugin_code_step,
    "archive_record": _step_archive_record,
    "go_to_automation_step": _step_go_to_automation_step,
    "exit_loop": _step_exit_loop,
    "start_automation": _step_start_automation,
    "change_field_value": _step_change_field_value,
    "modify_related_entities": _step_modify_related_entities,
    "create_related_entity": _step_create_related_entity,
    "initialize_variable": _step_initialize_variable,
    "update_variable": _step_update_variable,
    "call_llm": _step_call_llm,
    "file_content_extraction": _step_file_content_extraction,
    "audio_transcription": _step_audio_transcription,
    "assign_team_member": _step_assign_team_member,
    "schedule_activity": _step_schedule_activity,
    "send_related_contact_email": _step_send_related_contact_email,
    "send_related_contact_text": _step_send_related_contact_text,
    "notify_member_via_email": _step_notify_member_via_email,
    "notify_member_via_text": _step_notify_member_via_text,
    "math_operator": _step_math_operator,
    "search_records": _step_search_records,
    "find_single_record": _step_find_single_record,
    "call_automation": _step_call_automation,
    "return_values": _step_return_values,
}

# One line per wired step type, for `kizen automations step-types list`.
STEP_PURPOSES: dict[str, str] = {
    "condition": "branch on a filter, group membership or LLM decision",
    "delay": "wait a duration or until a time",
    "goal": "wait for a condition or event",
    "loop": "run its body once per item of an array variable",
    "stop_execution": "end this branch and set the run's final status",
    "code_step": "run Python",
    "plugin_code_step": "run a step an installed plugin ships",
    "archive_record": "archive the record",
    "go_to_automation_step": "jump to another step",
    "start_automation": "start another automation, which must be active",
    "change_field_value": (
        "set or clear a field; on a pipeline's stage it moves the record"
    ),
    "modify_related_entities": "update related records",
    "create_related_entity": "create a related record and link it",
    "initialize_variable": "declare an automation variable, at the front",
    "update_variable": "change an automation variable",
    "call_llm": "prompt an LLM, optionally with an MCP server's tools",
    "file_content_extraction": (
        "extract from a file on the record, a related record or a variable"
    ),
    "audio_transcription": (
        "transcribe audio on the record, a related record or a variable"
    ),
    "assign_team_member": "assign the record's owner (round-robin, role, field…)",
    "schedule_activity": "schedule an activity",
    "send_related_contact_email": "email a related contact",
    "send_related_contact_text": "text a related contact",
    "notify_member_via_email": "email a team member",
    "notify_member_via_text": "text a team member",
    "math_operator": "arithmetic into a variable or field",
    "search_records": "search an object into an array variable",
    "find_single_record": "find one record of an object into a variable or field",
    "call_automation": "run another automation, wait, and map what it returns",
    "return_values": "set what this automation returns to its caller",
    "branch": "run its children in parallel (a branch group)",
    "merge_branches": "rejoin a branch group",
    "next_or_finish": "close a loop body",
    "exit_loop": "end a loop early",
}


# See the module comment above `KNOWN_ENUM_CHOICES_TRIGGERS` for what this
# table is and isn't.
KNOWN_ENUM_CHOICES: dict[str, dict[str, KnownChoices]] = {
    "create_related_entity": {
        "new_entity_owner_type": KnownChoices(
            values=("assign_from_context_record", "newly_assigned_owner"),
            source=(
                "tests/fixtures/automations/create_and_modify_related.raw.json, "
                "form_submission.raw.json"
            ),
        ),
        "new_entity_owner_resolution": KnownChoices(
            values=("overwrite", "update_if_blank"),
            source="GET /api/docs/schema, 2026-12-08",
        ),
        "new_entity_stage_resolution": KnownChoices(
            values=("overwrite", "update_if_blank"),
            source="GET /api/docs/schema, 2026-12-08",
        ),
    },
    "schedule_activity": {
        "schedule.type": KnownChoices(
            values=("immediately", "with_delay", "on_or_around_date"),
            source=_SCHEMA_2026_10_30,
        ),
        "schedule.with_delay.delay_type": KnownChoices(
            values=("minute", "hour", "day"), source=_SCHEMA_2026_10_30
        ),
        "schedule.with_delay.delay_value_type": KnownChoices(
            values=("static", "automation_variable"), source=_SCHEMA_2026_10_30
        ),
        "schedule.with_delay.time_offset": KnownChoices(
            values=(
                "automation_time",
                "specific_time",
                "hours_before",
                "hours_after",
                "minutes_before",
                "minutes_after",
            ),
            source=_SCHEMA_2026_10_30,
        ),
        "schedule.on_or_around_date.date_offset": KnownChoices(
            values=("on_day", "on_day_and_time", "days_before", "days_after"),
            source=_SCHEMA_2026_10_30,
        ),
        "schedule.on_or_around_date.time_offset": KnownChoices(
            values=(
                "specific_time",
                "from_field",
                "from_variable",
                "hours_before",
                "hours_after",
                "minutes_before",
                "minutes_after",
            ),
            source=_SCHEMA_2026_10_30,
        ),
    },
    "notify_member_via_text": {
        "team_member.type": KnownChoices(
            values=(
                "owner",
                "last_active",
                "last_active_role",
                "team_selector_field",
                "employee",
            ),
            source="a create per value on cli-testing, 2026-11-16",
        ),
    },
    "find_single_record": {
        "filter_type": KnownChoices(
            values=("all_records", "custom_filter", "in_group", "not_in_group"),
            source=_SCHEMA_2026_11_25,
        ),
        "sort_direction": KnownChoices(
            values=("asc", "desc"), source=_SCHEMA_2026_11_25
        ),
        "when_no_records_found": KnownChoices(
            values=("error", "blank"), source=_SCHEMA_2026_11_25
        ),
        "when_multiple_records_found": KnownChoices(
            values=("use_first", "error", "blank"), source=_SCHEMA_2026_11_25
        ),
        "conflict_resolution": KnownChoices(
            values=(
                "overwrite",
                "add_only",
                "update_if_blank",
                "overwrite_except_null",
            ),
            source=_SCHEMA_2026_11_25,
        ),
    },
    "call_automation": {
        "return_value_assignments[].value_resolution": KnownChoices(
            values=(
                "overwrite",
                "overwrite_except_null",
                "update_if_blank",
                "add_only",
            ),
            source=_SCHEMA_2026_12_08,
        ),
    },
    "return_values": {
        "after_return": KnownChoices(
            values=("continue", "stop"), source=_SCHEMA_2026_12_08
        ),
    },
}

assert set(KNOWN_ENUM_CHOICES) <= set(_STEP_BUILDERS), (
    "KNOWN_ENUM_CHOICES has an entry for a step type _STEP_BUILDERS doesn't wire"
)
assert set(KNOWN_ENUM_CHOICES_TRIGGERS) <= set(_TRIGGER_BUILDERS), (
    "KNOWN_ENUM_CHOICES_TRIGGERS has an entry for a trigger type "
    "_TRIGGER_BUILDERS doesn't wire"
)


# block key (the wire dict key a step/trigger's config rides under, e.g.
# "action_create_related_entity", "trigger_on_or_around_date" — the exact
# mapping `_block_field_for()` / `trigger_config_field()` already use when building a
# payload) -> (step_or_trigger_type, its KnownChoices table).
_KNOWN_CHOICES_BLOCK_TABLES: dict[str, tuple[str, dict[str, KnownChoices]]] = {
    **{
        _block_field_for(step_type): (step_type, table)
        for step_type, table in KNOWN_ENUM_CHOICES.items()
    },
    **{
        trigger_config_field(trigger_type): (trigger_type, table)
        for trigger_type, table in KNOWN_ENUM_CHOICES_TRIGGERS.items()
    },
}


def _flatten_error_leaves(node: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """Dotted-path leaves of a nested DRF error dict, a list's items as
    ``[]``.

    ``{"team_member": {"type": ["... not a valid choice."]}}`` ->
    ``[("team_member.type", ["... not a valid choice."])]``.
    """
    if isinstance(node, dict):
        out: list[tuple[str, Any]] = []
        for key, value in node.items():
            child = f"{prefix}.{key}" if prefix else key
            out.extend(_flatten_error_leaves(value, child))
        return out
    if isinstance(node, list) and any(isinstance(item, dict) for item in node):
        return [
            leaf
            for item in node
            if isinstance(item, dict)
            for leaf in _flatten_error_leaves(item, f"{prefix}[]")
        ]
    return [(prefix, node)]


def _is_invalid_choice_message(leaf: Any) -> bool:
    if isinstance(leaf, list):
        return any(_is_invalid_choice_message(item) for item in leaf)
    return isinstance(leaf, str) and "not a valid choice" in leaf.lower()


def known_choices_addendum(raw: Any) -> str | None:
    """Enrich a failed automation op's raw error body with whatever this
    repo already knows about a rejected enum value, or ``None``.

    Walks the whole error tree (the exact top-level nesting isn't pinned to
    one depth) looking for a dict key naming a wired step/trigger block that
    also has an entry in `KNOWN_ENUM_CHOICES`/`KNOWN_ENUM_CHOICES_TRIGGERS`.
    Within that block, every leaf error message containing "not a valid
    choice" at a known field path gets the known values appended — a single
    400 can carry several simultaneous field rejections. Anything else — an
    unrecognized field, an unrecognized block, a different kind of error —
    is left alone: "we don't know this one" must come back as ``None``, never
    a crash or a misleading guess.
    """
    hits = _search_for_known_choice(raw)
    return " ".join(hits) if hits else None


def _search_for_known_choice(node: Any) -> list[str]:
    if isinstance(node, dict):
        hits = [
            hit for key, value in node.items() for hit in _match_known_block(key, value)
        ]
        for value in node.values():
            hits.extend(_search_for_known_choice(value))
        return hits
    if isinstance(node, list):
        return [hit for item in node for hit in _search_for_known_choice(item)]
    return []


def _match_known_block(key: str, value: Any) -> list[str]:
    if not isinstance(value, dict):
        return []
    entry = _KNOWN_CHOICES_BLOCK_TABLES.get(key)
    if entry is None:
        return []
    block_type, table = entry
    hits = []
    for path, leaf in _flatten_error_leaves(value):
        known = table.get(path)
        if known is not None and _is_invalid_choice_message(leaf):
            hits.append(
                f"Known valid values for {block_type}.{path}: "
                f"{', '.join(known.values)} (source: {known.source})."
            )
    return hits
