"""Read tools for automations in a Kizen environment."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from typing import Any

from kizen_builder.api import automations as auto_api
from kizen_builder.api import messages as messages_api
from kizen_builder.api.client import KizenAPIError, KizenClient
from kizen_builder.config import load_env_config

_NOTIFY_MEMBER_ACTION_FIELDS = (
    "action_notify_member_via_email",
    "action_notify_member_via_text",
)


def _reconcile_notify_member_message_links(
    client: KizenClient, raw: dict[str, Any]
) -> None:
    """Stamp automation_step back onto notify_member_via_email/text steps'
    message resources after a PUT.

    See :func:`kizen_builder.api.messages.set_automation_message_step` — the
    PUT that creates/clones the message doesn't set this FK on its own.
    Self-healing (safe to call after every write, including ones untouched
    by this PUT): best-effort, a failure here shouldn't fail the step write.
    """
    for step in raw.get("steps") or []:
        step_id = step.get("id")
        if not step_id:
            continue
        for field in _NOTIFY_MEMBER_ACTION_FIELDS:
            block = step.get(field)
            message_id = block.get("id") if isinstance(block, dict) else None
            if message_id:
                with contextlib.suppress(KizenAPIError):
                    messages_api.set_automation_message_step(
                        client, message_id, step_id
                    )


def list_automations(folder: str | None = None) -> list[dict[str, Any]]:
    """Return a summary of every automation in the configured env.

    ``folder`` filters to automations in one folder, matched by folder name
    or UUID (the root folder is a real folder named `<business_root>`, not
    an absence of one — every automation's `folder` is always populated).
    A name two folders share is refused.
    """
    config = load_env_config()
    folder_id = None
    with KizenClient(config) as client:
        if folder:
            from kizen_builder.tools.planners.automations import _find_folder

            folder_id = _find_folder(folder, auto_api.list_folders(client))["id"]
        raw = auto_api.list_automations(client)

    out: list[dict[str, Any]] = []
    for a in raw:
        f = a.get("folder") or {}
        out.append(
            {
                "env": config.name,
                "id": a.get("id"),
                "name": a.get("name"),
                "api_name": a.get("api_name"),
                "type": a.get("type"),
                "active": a.get("active"),
                "revision": a.get("revision"),
                "custom_object_id": (a.get("custom_object") or {}).get("id"),
                "custom_object_name": (a.get("custom_object") or {}).get("name"),
                "folder_id": f.get("id"),
                "folder_name": f.get("name"),
                "number_active": a.get("number_active"),
                "number_paused": a.get("number_paused"),
                "number_completed": a.get("number_completed"),
            }
        )

    if folder_id:
        out = [a for a in out if a["folder_id"] == folder_id]
    return out


def list_llm_models() -> list[dict[str, Any]]:
    """Flatten the automations metadata endpoint's LLM catalog into one row
    per (provider, model) — the live source for `call_llm`'s `model_name` +
    `business_plugin_app_id` pairing (see `kizen automations step-types show
    call_llm`).
    """
    config = load_env_config()
    with KizenClient(config) as client:
        return auto_api.llm_model_rows(auto_api.get_metadata(client))


def get_automation(api_name: str) -> dict[str, Any]:
    """Return one automation in full, including triggers and steps."""
    config = load_env_config()
    with KizenClient(config) as client:
        listing = auto_api.list_automations(client)
        match = next((a for a in listing if a.get("api_name") == api_name), None)
        if match is None:
            raise LookupError(f"no automation with api_name '{api_name}'")
        detail = auto_api.get_automation(client, match["id"])
    return summarize_automation(detail, config.name)


def summarize_automation(detail: dict[str, Any], env: str) -> dict[str, Any]:
    """The raw GET as summary rows: no step keys, no configs, nothing
    translated, so it reads any automation."""
    triggers = []
    for t in detail.get("triggers") or []:
        row = {
            "id": t.get("id"),
            "trigger_type": t.get("trigger_type"),
            "description": t.get("description"),
        }
        if t.get("trigger_type") == "webhook":
            row["auth_type"] = (t.get("trigger_webhook") or {}).get("auth_type")
        triggers.append(row)

    steps = []
    for s in detail.get("steps") or []:
        cond = s.get("step_condition")
        steps.append(
            {
                "id": s.get("id"),
                "step_type": s.get("step_type"),
                "order": s.get("order"),
                "description": s.get("description"),
                "parent_step_id": s.get("parent_step_id"),
                "parent_condition": s.get("parent_condition"),
                "yes_step_ids": [x.get("id") for x in (cond.get("yes_steps") or [])]
                if cond
                else None,
                "no_step_ids": [x.get("id") for x in (cond.get("no_steps") or [])]
                if cond
                else None,
            }
        )

    return {
        "env": env,
        "id": detail.get("id"),
        "name": detail.get("name"),
        "api_name": detail.get("api_name"),
        "type": detail.get("type"),
        "active": detail.get("active"),
        "revision": detail.get("revision"),
        "custom_object": detail.get("custom_object"),
        "triggers": triggers,
        "steps": sorted(steps, key=lambda s: s.get("order") or 0),
        "raw": detail,
    }


def roundtrip_automation(api_name: str, execute: bool = False) -> dict[str, Any]:
    """GET → translate → (optionally) PUT unchanged → GET → semantic diff.

    The empirical fidelity test for the live→wire translator: a PUT of the
    translated payload must be a semantic no-op. Returns the payload, any
    structural validation problems, and — when executed — the drift between
    the before/after GET responses (empty list = PASS).
    """
    from kizen_builder.tools.planners.automations import omit_unchanged_fallbacks
    from kizen_builder.translate import (
        live_to_payload,
        semantic_diff,
        validate_payload,
    )

    config = load_env_config()
    with KizenClient(config) as client:
        listing = auto_api.list_automations(client)
        match = next((a for a in listing if a.get("api_name") == api_name), None)
        if match is None:
            raise LookupError(f"no automation with api_name '{api_name}'")
        before = _get_raw(client, match["id"])
        payload = live_to_payload(before)
        payload["steps"] = omit_unchanged_fallbacks(
            payload["steps"], before.get("steps") or []
        )
        problems = validate_payload(payload)
        result: dict[str, Any] = {
            "env": config.name,
            "api_name": api_name,
            "id": match["id"],
            "revision_before": before.get("revision"),
            "n_steps": len(payload.get("steps") or []),
            "n_triggers": len(payload.get("triggers") or []),
            "validation_problems": problems,
            "payload": payload,
            "executed": False,
            **_live_warnings(client, before, payload, listing),
        }
        if not execute or problems:
            return result
        auto_api.update_automation(
            client,
            match["id"],
            payload,
            last_revision=payload.get("last_revision"),
        )
        after = auto_api.get_automation(client, match["id"])
        result["executed"] = True
        result["revision_after"] = after.get("revision")
        result["drift"] = [
            {"path": p, "before": a, "after": b}
            for p, a, b in semantic_diff(before, after)
        ]
    return result


def _fetch_raw(client: KizenClient, api_name: str) -> dict[str, Any]:
    return _fetch_with_listing(client, api_name)[0]


def _fetch_with_listing(
    client: KizenClient, api_name: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The automation's raw GET, and the automation listing it was found in."""
    listing = auto_api.list_automations(client)
    match = next((a for a in listing if a.get("api_name") == api_name), None)
    if match is None:
        raise LookupError(f"no automation with api_name '{api_name}'")
    return _get_raw(client, match["id"]), listing


def _get_raw(client: KizenClient, automation_id: str) -> dict[str, Any]:
    from kizen_builder.api.integration_secrets import list_integration_secrets
    from kizen_builder.tools.planners.automations import mark_recreated_secrets

    def names() -> set[str] | None:
        try:
            return {s["api_name"] for s in list_integration_secrets(client)}
        except KizenAPIError:
            return None

    raw = auto_api.get_automation(client, automation_id)
    mark_recreated_secrets(raw, names)
    return raw


def _live_warnings(
    client: KizenClient,
    raw: dict[str, Any],
    payload: dict[str, Any],
    listing: list[dict[str, Any]],
) -> dict[str, Any]:
    """`{"warnings": [...]}` when a start_automation target is inactive or a
    step runs on a deprecated model, either of which makes Kizen refuse a PUT
    of the automation as it stands, or a step holds a deleted secret, which a
    PUT leaves out; else `{}`."""
    from kizen_builder.tools.planners.automations import inactive_start_targets
    from kizen_builder.translate import dropped_secret_warnings

    warnings = [
        *inactive_start_targets(payload.get("steps") or [], listing),
        *_deprecated_model_warnings(client, raw, payload),
        *dropped_secret_warnings(raw, payload.get("steps") or []),
    ]
    return {"warnings": warnings} if warnings else {}


def _deprecated_model_warnings(
    client: KizenClient, raw: dict[str, Any], payload: dict[str, Any]
) -> list[str]:
    from kizen_builder.translate import deprecated_model_warnings

    return deprecated_model_warnings(
        raw,
        payload.get("steps") or [],
        lambda: auto_api.llm_model_rows(auto_api.get_metadata(client)),
    )


class UntranslatedAutomation(Exception):
    """The automation was read but couldn't be translated; ``summary`` is
    what `summarize_automation` makes of the raw GET."""

    def __init__(self, reason: str, summary: dict[str, Any]) -> None:
        super().__init__(reason)
        self.summary = summary


def show_automation(api_name: str) -> dict[str, Any]:
    """The automation as a translated wire payload — synthesized step keys
    included — for tree rendering and as the source of step-edit handles.
    Raises `UntranslatedAutomation`, carrying the summary, when the
    translation fails."""
    from kizen_builder.translate import exit_loop_dead_end_warnings, live_to_payload

    config = load_env_config()
    with KizenClient(config) as client:
        raw, listing = _fetch_with_listing(client, api_name)
        try:
            payload = live_to_payload(raw)
        except Exception as e:  # any translator failure: the read still works
            summary = summarize_automation(raw, config.name)
            raise UntranslatedAutomation(str(e) or type(e).__name__, summary) from e
        warnings = [
            *_live_warnings(client, raw, payload, listing).get("warnings", []),
            *exit_loop_dead_end_warnings(payload["steps"]),
        ]
    return {
        "env": config.name,
        "api_name": api_name,
        "id": raw["id"],
        "revision": raw.get("revision"),
        "active": raw.get("active"),
        "name": raw.get("name"),
        "custom_object_name": (raw.get("custom_object") or {}).get("name"),
        "is_callable": raw.get("is_callable"),
        "payload": payload,
        **({"warnings": warnings} if warnings else {}),
    }


def patch_steps(
    api_name: str,
    mutate: Any,
    execute: bool = False,
) -> dict[str, Any]:
    """The one loop every step-level verb runs through.

    GET → translate → ``mutate(payload, raw)`` (in-memory graph surgery;
    returns a report) → validate the graph → with ``execute``, PUT atomically
    (``last_revision`` guards against concurrent edits), re-GET, and report
    the before/after semantic diff as evidence of exactly what changed.
    ``step_keys`` maps each step's key in the report to the key a read gives
    it after the write: planned, then read from the re-GET once applied.
    """
    from kizen_builder.tools.planners.automations import (
        inactive_start_targets,
        omit_unchanged_fallbacks,
    )
    from kizen_builder.translate import (
        dropped_secret_warnings,
        exit_loop_dead_end_warnings,
        live_to_payload,
        planned_step_keys,
        resolve_exit_loop_targets,
        semantic_diff,
        validate_payload,
        written_step_keys,
    )

    config = load_env_config()
    with KizenClient(config) as client:
        before, listing = _fetch_with_listing(client, api_name)
        payload = live_to_payload(before)
        report = mutate(payload, before)
        payload["steps"] = omit_unchanged_fallbacks(
            payload["steps"], before.get("steps") or []
        )
        resolve_exit_loop_targets(payload["steps"])
        problems = validate_payload(payload)
        calls = [s for s in payload["steps"] if s["type"] == "call_automation"]
        warnings = [
            *exit_loop_dead_end_warnings(payload["steps"]),
            *_deprecated_model_warnings(client, before, payload),
            *inactive_start_targets(calls, listing),
            *dropped_secret_warnings(before, payload["steps"]),
        ]
        result: dict[str, Any] = {
            "env": config.name,
            "api_name": api_name,
            "id": before["id"],
            "revision_before": before.get("revision"),
            "report": report,
            "validation_problems": problems,
            **({"warnings": warnings} if warnings else {}),
            "payload": payload,
            "step_keys": planned_step_keys(payload["steps"]),
            "executed": False,
        }
        if problems or not execute:
            return result
        auto_api.update_automation(
            client,
            before["id"],
            payload,
            last_revision=payload.get("last_revision"),
        )
        after = auto_api.get_automation(client, before["id"])
        _reconcile_notify_member_message_links(client, after)
        result["executed"] = True
        result["revision_after"] = after.get("revision")
        result["step_keys"] = written_step_keys(payload["steps"], after)
        result["diff"] = [
            {"path": p, "before": a, "after": b}
            for p, a, b in semantic_diff(before, after)
        ]
    return result


def _patch_field(
    api_name: str, field: str, value: Any, execute: bool = False
) -> dict[str, Any]:
    """Set one top-level field with ``PATCH {field, last_revision}``.

    The steps aren't read into a payload or sent, so a step the CLI can't
    translate doesn't block it. Reports a before/after value pair and the
    PATCH body.
    """
    config = load_env_config()
    with KizenClient(config) as client:
        before, listing = _fetch_with_listing(client, api_name)
        body = {field: value, "last_revision": before.get("revision")}
        warnings = (
            _inactive_start_targets_in_raw(before, listing)
            if field == "active" and value
            else []
        )
        result: dict[str, Any] = {
            "env": config.name,
            "api_name": api_name,
            "id": before["id"],
            "revision_before": before.get("revision"),
            "field": field,
            "before": before.get(field),
            "after": value,
            "no_op": before.get(field) == value,
            "body": body,
            "executed": False,
            **({"warnings": warnings} if warnings else {}),
        }
        if not execute:
            return result
        auto_api.patch_automation(client, before["id"], body)
        after = auto_api.get_automation(client, before["id"])
        result["executed"] = True
        result["revision_after"] = after.get("revision")
    return result


def _inactive_start_targets_in_raw(
    raw: dict[str, Any], listing: list[dict[str, Any]]
) -> list[str]:
    """Kizen accepts a PATCH that activates an automation whose
    start_automation or call_automation target is inactive (confirmed live
    2026-12-08), so `activate` warns. Read from the raw GET: the steps aren't
    translated."""
    from kizen_builder.tools.planners.automations import inactive_start_targets
    from kizen_builder.translate import synthesize_step_keys

    keys = synthesize_step_keys(raw)
    steps = [
        {
            "key": keys[s["id"]],
            "type": s.get("step_type"),
            "action_start_automation": {
                "automation_ids": [
                    a.get("id")
                    for a in (s.get("action_start_automation") or {}).get("automations")
                    or []
                ]
            },
            "action_call_automation": {
                "target_automation_id": (
                    (s.get("action_call_automation") or {}).get("target_automation")
                    or {}
                ).get("id")
            },
        }
        for s in raw.get("steps") or []
    ]
    return inactive_start_targets(steps, listing, activating=True)


def set_active(api_name: str, active: bool, execute: bool = False) -> dict[str, Any]:
    """Flip an automation's `active` flag without re-authoring its full spec."""
    return _patch_field(api_name, "active", active, execute)


def move_to_folder(
    api_name: str, folder_id: str, folder_name: str | None, execute: bool = False
) -> dict[str, Any]:
    """Move one automation into a folder through `folders/move`, which leaves
    the automation itself alone (confirmed live 2026-10-30), so this works
    whatever steps it has. Root is the `<business_root>` folder."""
    config = load_env_config()
    with KizenClient(config) as client:
        before = _fetch_raw(client, api_name)
        current = before.get("folder")
        result: dict[str, Any] = {
            "env": config.name,
            "api_name": api_name,
            "id": before["id"],
            "revision_before": before.get("revision"),
            "field": "folder",
            "before": current,
            "after": {"id": folder_id, "name": folder_name},
            "no_op": (current or {}).get("id") == folder_id,
            "executed": False,
        }
        if not execute or result["no_op"]:
            return result
        auto_api.move_automations(client, [before["id"]], folder_id)
        after = auto_api.get_automation(client, before["id"])
        result["executed"] = True
        result["revision_after"] = after.get("revision")
    return result


def list_folders() -> list[dict[str, Any]]:
    """Return every automation folder in the configured env.

    Confirmed live — see api/automations.py's folders section.
    """
    config = load_env_config()
    with KizenClient(config) as client:
        return auto_api.list_folders(client)


def list_subfolders(identifier: str) -> list[dict[str, Any]]:
    """Return the subfolders of one folder (by id or name).

    Confirmed live — see api/automations.py's folders section.
    """
    config = load_env_config()
    with KizenClient(config) as client:
        from kizen_builder.tools.planners.automations import _find_folder

        match = _find_folder(identifier, auto_api.list_folders(client))
        return auto_api.list_subfolders(client, match["id"])


def check_step_spec(
    step: dict[str, Any],
    payload: dict[str, Any],
    target_object: str | None,
    live_step: dict[str, Any] | None = None,
) -> list[str]:
    """Run ``automations create``'s per-step checks on a step for ``steps
    add``/``edit``, against the variables the live automation declares and
    its object's api_name. For an edit, ``live_step`` is the step being
    edited: a wrong merge-field form the edit brings in is an error even
    though the step has an id. Raises `SpecProblems` listing every error;
    returns the warnings as lines for the report."""
    from kizen_builder.tools.automation_check import (
        block_rule_errors,
        check_step,
        declared_variables,
        merge_fields_against_live,
    )
    from kizen_builder.tools.findings import SpecProblems

    is_global = payload.get("type") == "global"
    errors, warnings = check_step(
        step,
        declared_variables(payload["steps"]),
        is_global=is_global,
        target_object=target_object,
    )
    if live_step is not None:
        errors, warnings = merge_fields_against_live(
            errors, warnings, step, live_step, None if is_global else target_object
        )
    errors += block_rule_errors(step)
    if errors:
        raise SpecProblems(errors, warnings)
    return [f.text() + (f" (see: {f.hint})" if f.hint else "") for f in warnings]


def build_wire_step(
    spec: dict[str, Any],
    payload: dict[str, Any],
    target_object: str | None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Build one wire step from a spec-shaped dict (same shapes as
    ``automations create`` step specs: field_refs, api_names, or raw wire).
    Linkage fields are ignored here — placement belongs to insert_step. Any
    ``id`` on the spec is dropped too: this builds a *new* step, and a spec
    authored by copying an existing step's ``steps get`` output must not
    carry that step's id along and hijack its identity. A ``loop`` goes
    through :func:`build_wire_loop` instead. A plugin step's binding
    warnings go into ``warnings``.
    """
    from kizen_builder.tools.plans import PlanError

    if spec.get("step_type") == "next_or_finish":
        raise PlanError(
            "a next_or_finish can't be added on its own; 'steps add' of a loop "
            "adds the loop's next_or_finish with it."
        )
    return _build_wire(spec, payload, target_object, warnings)


def build_wire_loop(
    spec: dict[str, Any], payload: dict[str, Any], target_object: str | None
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Build a loop, its ``next_or_finish`` and its item variable step, as
    Kizen's builder does. The item variable is always created, named
    ``<array>_item`` (``_2``, ``_3``… when taken), with the array's type. It is
    ``None`` when the payload declares no such array: validation then refuses
    the loop. Placement belongs to :func:`steps.insert_loop`.
    """
    from kizen_builder.tools.planners.automations import _unwrap_variable_name
    from kizen_builder.tools.plans import PlanError

    block = dict(spec.get("step_loop") or {})
    array = _unwrap_variable_name(block.get("array_variable"))
    if "item_variable" in block:
        raise PlanError(
            "step_loop.item_variable can't be set in 'steps add': the item "
            f"variable is created automatically, named '{array}_item'. Remove it "
            "from the spec."
        )
    declared: dict[str, dict[str, Any]] = {}
    for s in payload["steps"]:
        var = (s.get("action_initialize_variable") or {}).get("variable")
        if s["type"] == "initialize_variable" and isinstance(var, dict):
            declared.setdefault(var.get("name") or "", var)
    item_name, n = f"{array}_item", 2
    while item_name in declared:
        item_name, n = f"{array}_item_{n}", n + 1

    block["item_variable"] = item_name
    loop = _build_wire(
        {
            **spec,
            "step_loop": block,
            "description": spec.get("description") or f"For each item in '{array}'",
        },
        payload,
        target_object,
    )
    closer = _build_wire(
        {
            "step_type": "next_or_finish",
            "description": "Next item or finish loop and continue",
        },
        payload,
        target_object,
    )
    item = None
    if array in declared:
        variable = {
            "name": item_name,
            "data_type": declared[array].get("data_type"),
            "is_array": False,
        }
        if declared[array].get("data_subtype"):
            variable["data_subtype"] = declared[array]["data_subtype"]
        item = _build_wire(
            {
                "step_type": "initialize_variable",
                "description": "Item Reference Variable",
                "action_initialize_variable": {"sources": [], "variable": variable},
            },
            payload,
            target_object,
        )
    return loop, closer, item


def _build_wire(
    spec: dict[str, Any],
    payload: dict[str, Any],
    target_object: str | None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    from kizen_builder.models.spec import AutomationStepDef
    from kizen_builder.tools.planners.automations import (
        LiveContext,
        _build_step_payload,
        plugin_binding_warnings,
    )
    from kizen_builder.tools.steps import synthesize_key

    spec = dict(spec)
    for linkage in ("parent_key", "parent_branch", "id"):
        spec.pop(linkage, None)
    spec["order"] = 0  # placeholder; insert_step assigns real placement
    spec.setdefault("key", synthesize_key(payload, spec["step_type"]))
    step_def = AutomationStepDef.model_validate(spec)
    ctx = LiveContext()
    wire = _build_step_payload(step_def, _payload_auto(payload, target_object), ctx)
    if warnings is not None:
        warnings += plugin_binding_warnings([wire], ctx)
    return wire


def _payload_auto(payload: dict[str, Any], target_object: str | None) -> Any:
    """The AutomationDef a step builder sees in `steps add`/`edit`. Its steps
    are the live payload's wire steps, unvalidated: builders read them only
    for variable declarations (a condition comparing a field to a variable)."""
    from kizen_builder.models.spec import AutomationDef

    auto = AutomationDef(
        name=payload["name"],
        api_name=payload["api_name"],
        type=payload["type"],
        target_object=target_object,
    )
    return auto.model_copy(update={"steps": payload["steps"]})


def normalize_step_patch(
    patch: dict[str, Any],
    key: str,
    step_type: str,
    payload: dict[str, Any],
    target_object: str | None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Run a patch's config block through the type's read→write builder.

    Lets `steps edit` accept the same authoring shapes as create specs
    (field_refs, api_names) as well as raw wire dicts — builders are
    idempotent on wire shapes (enforced by
    `test_builders_rebuild_wire_blocks_unchanged`). A block key the builder
    doesn't read is refused, and an initialize_variable's `variable` must pass
    `AutomationVariableConfig`. The patched block then gets the same HTML
    sides and checks `automations create`/`update` and `steps add` apply
    (`_render_text_html`, `_resolve_llm_plugin_app`, `_built_block_problem`).
    A `stop_execution` block keeps the live step's `action` and `notify`
    where it leaves them out, and gets `stop_and_complete` when neither has
    an action. An AI step keeps the live `output_format` and fallback model
    (see `_settle_live_fallback`), an initialize_variable the live
    `is_return_variable`, and a code or plugin step its live `secrets`, when
    the patch leaves them out. A plugin step pointed at another step gets that
    one's declared secrets.
    """
    from pydantic import ValidationError
    from pydantic_core import InitErrorDetails

    from kizen_builder.filtering import VariableReferenceError
    from kizen_builder.models.spec import AutomationVariableConfig
    from kizen_builder.tools.planners.automations import (
        _LLM_STEP_TYPES,
        _STEP_BUILDERS,
        _STOP_EXECUTION_DEFAULT_ACTION,
        LiveContext,
        _block_field_for,
        _built_block_problem,
        _output_format_problem,
        _reject_unhonoured_keys,
        _render_text_html,
        _resolve_goal_trigger_stages,
        _resolve_llm_plugin_app,
        _settle_live_fallback,
        declared_secrets,
        plugin_binding_warnings,
        runs_same_plugin_step,
    )
    from kizen_builder.tools.plans import PlanError
    from kizen_builder.tools.steps import find_step

    cfg_key = _block_field_for(step_type)
    builder = _STEP_BUILDERS.get(step_type)
    if cfg_key in patch and builder is not None and isinstance(patch[cfg_key], dict):
        # Strict, not live: `steps get` prints translated blocks, so an
        # unsent_on_read key here is one the author set and the edit would drop.
        _reject_unhonoured_keys(builder, patch[cfg_key], f"step '{key}' {cfg_key}")
        variable = patch[cfg_key].get("variable")
        keep_return_variable = False
        if step_type == "initialize_variable" and isinstance(variable, dict):
            # A PUT without it resets the variable to false, so a patch that
            # leaves it out keeps the live value, as `update` does.
            live_variable = (find_step(payload, key).get(cfg_key) or {}).get(
                "variable"
            ) or {}
            keep_return_variable = (
                "is_return_variable" not in variable
                and live_variable.get("is_return_variable") is True
            )
            try:
                AutomationVariableConfig.model_validate(variable)
            except ValidationError as e:
                # Re-rooted at the step so the loc reads as `steps add`'s does.
                rerooted = [
                    InitErrorDetails(
                        type=err["type"],
                        loc=(cfg_key, "variable", *err["loc"]),
                        input=err["input"],
                        ctx=err.get("ctx", {}),
                    )
                    for err in e.errors()
                ]
                raise ValidationError.from_exception_data(e.title, rerooted) from e
        auto = _payload_auto(payload, target_object)
        ctx = LiveContext()
        try:
            block = _resolve_goal_trigger_stages(step_type, patch[cfg_key], auto, ctx)
            built = builder(dict(block), auto, ctx)
            _render_text_html(step_type, built, auto, ctx)
        except (PlanError, VariableReferenceError) as e:
            raise PlanError(f"step '{key}': {e}") from e
        if step_type == "stop_execution":
            live = find_step(payload, key).get(cfg_key) or {}
            kept = {
                k: live[k]
                for k in ("action", "notify")
                if k not in patch[cfg_key] and live.get(k) is not None
            }
            built = {**kept, **built}
            built.setdefault("action", _STOP_EXECUTION_DEFAULT_ACTION)
        if step_type in _LLM_STEP_TYPES and "output_format" not in built:
            # Kizen keeps the schema a PUT leaves out, so show it as kept.
            for step in payload["steps"]:
                schema = (step.get(cfg_key) or {}).get("output_format")
                if step["key"] == key and schema is not None:
                    built["output_format"] = schema
                    if problem := _output_format_problem(key, built, kept=True):
                        raise PlanError(problem)
        if (
            step_type in ("code_step", "plugin_code_step")
            and "secrets" not in patch[cfg_key]
        ):
            live = find_step(payload, key).get(cfg_key) or {}
            if step_type == "code_step" or runs_same_plugin_step(built, live):
                built["secrets"] = live.get("secrets") or []
            else:
                built["secrets"] = declared_secrets(key, built, ctx)
        if keep_return_variable:
            built["variable"] = {**built["variable"], "is_return_variable": True}
        patch[cfg_key] = built
        live_block = next(
            (s.get(cfg_key) for s in payload["steps"] if s["key"] == key), None
        )
        _, removed = _settle_live_fallback(step_type, key, built, live_block)
        if removed and warnings is not None:
            warnings.append(removed)
        _resolve_llm_plugin_app(step_type, key, built, ctx, live_block)
        problem = _built_block_problem(step_type, key, patch[cfg_key], auto, ctx)
        if problem:
            raise PlanError(problem)
        if warnings is not None:
            wire = {"key": key, "type": step_type, cfg_key: patch[cfg_key]}
            warnings += plugin_binding_warnings([wire], ctx)
    return patch


def _override_value(value: Any) -> str | None:
    """Coerce an override value to the string the API expects (nullable).

    The wire type is a string the server re-parses by the variable's
    data_type, so booleans go as lowercase ``true``/``false`` and numbers as
    their str(); ``None`` stays null. Strings pass through untouched.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    return str(value)


def start_automation(
    api_name: str,
    record_id: str | None = None,
    *,
    client_id: str | None = None,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Trigger an automation on one entity, optionally seeding variables.

    ``variables`` is a ``{name: value}`` map (e.g. from ``--var``); it's
    validated against the automation's declared variables and translated to
    the API's ``variable_overrides`` list. The entity id is routed to
    ``client_id`` for contact (``client_client``) automations and
    ``record_id`` otherwise, so callers pass one id and don't have to know
    which field the object needs. Returns the execution ID.
    """
    config = load_env_config()
    with KizenClient(config) as client:
        listing = auto_api.list_automations(client)
        match = next((a for a in listing if a.get("api_name") == api_name), None)
        if match is None:
            raise LookupError(f"no automation with api_name '{api_name}'")
        detail = auto_api.get_automation(client, match["id"])

        # An inactive automation can't be started — the API answers a bare
        # HTTP 400 ("automation must be active"). Catch it here so the caller
        # gets an actionable message instead of a raw wire error.
        if not detail.get("active"):
            raise LookupError(
                f"automation '{api_name}' is inactive — activate it in Kizen "
                "before starting it (the API rejects starts on inactive "
                "automations)."
            )

        overrides: list[dict[str, Any]] | None = None
        if variables:
            declared = {v.get("name"): v for v in (detail.get("variables") or [])}
            unknown = [name for name in variables if name not in declared]
            if unknown:
                known = ", ".join(sorted(n for n in declared if n)) or "(none)"
                raise LookupError(
                    f"automation '{api_name}' has no variable(s): "
                    f"{', '.join(unknown)}. Declared variables: {known}"
                )
            overrides = [
                {"variable_name": name, "value": _override_value(val)}
                for name, val in variables.items()
            ]

        # Contacts are addressed by client_id, custom-object records by
        # record_id. Route the single caller-supplied id accordingly unless
        # the caller was explicit.
        obj = detail.get("custom_object") or {}
        is_record_based = bool(obj)
        if is_record_based and record_id is None and client_id is None:
            raise LookupError(
                f"automation '{api_name}' is record-based (object "
                f"'{obj.get('name')}') — pass --record <uuid>. Only global "
                "(record-less) automations can start without a record."
            )
        is_contact = obj.get("name") == "client_client"
        if is_contact and record_id is not None and client_id is None:
            client_id, record_id = record_id, None

        resp = auto_api.start_automation(
            client,
            api_name,
            record_id=record_id,
            client_id=client_id,
            variable_overrides=overrides,
        )

    execution = resp.get("execution")
    exec_id = execution.get("id") if isinstance(execution, dict) else execution
    return {
        "env": config.name,
        "execution_id": exec_id,
        "record_id": record_id,
        "client_id": client_id,
        "variable_overrides": overrides,
        "raw": resp,
    }


# AutomationExecutionStatusEnum (named so in the 2026-12-08 schema; first
# confirmed live 2026-08-13). The three paused_* variants are their own
# outcome (halted, resumable), not a failure and not "still running" — see
# wait_for_execution below. `blocked` (a run queued behind an earlier one by
# the concurrency limit, 2026-12-08) is non-terminal, so it isn't here.
_TERMINAL_EXECUTION_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "paused",
        "paused_by_automation",
        "paused_by_failure",
    }
)
PAUSED_EXECUTION_STATUSES = frozenset(
    {"paused", "paused_by_automation", "paused_by_failure"}
)
# A transient poll failure (network blip, 5xx) is tolerated this many times
# in a row before wait_for_execution gives up and re-raises. Public (no
# leading underscore) because cli/automations.py's _RunStream reuses it for
# the same tolerance on its own get_execution_history() polling.
MAX_CONSECUTIVE_POLL_ERRORS = 3


def _summarize_execution(config_name: str, raw: dict[str, Any]) -> dict[str, Any]:
    """The GET .../automation-execution/{id} -> summary-dict mapping shared by
    get_execution() and wait_for_execution(), so both return the same keys.

    The API has no started_at/finished_at; it exposes `created` (when the
    execution began) and `updated` (last state change ≈ finish for a
    completed run). Mirror list_executions, which maps started_at ← created.
    ``finished_at`` stays None until the status is terminal: a `blocked` or
    `active` run's ``updated`` is not a finish.
    """
    record = raw.get("record") or {}
    automation = raw.get("automation") or {}
    summary: dict[str, Any] = {
        "env": config_name,
        "execution_id": raw.get("id"),
        "status": raw.get("status"),
        "automation_api_name": automation.get("api_name")
        or raw.get("automation_api_name"),
        "record_id": record.get("id") or raw.get("record_id"),
        "started_at": raw.get("created"),
        "finished_at": raw.get("updated")
        if raw.get("status") in _TERMINAL_EXECUTION_STATUSES
        else None,
        "raw": raw,
    }
    # Only present on a halted execution (confirmed live on paused_by_failure,
    # 2026-08-13): the exact step it stopped on and whether it branches. Add
    # it only when the API actually sends it, so a normal (non-paused) read's
    # summary shape is unchanged.
    paused_on_step = raw.get("paused_on_step")
    if paused_on_step:
        summary["paused_on_step"] = paused_on_step
    return summary


def get_execution(execution_id: str) -> dict[str, Any]:
    """Return details for one automation execution."""
    config = load_env_config()
    with KizenClient(config) as client:
        raw = auto_api.get_execution(client, execution_id)
    return _summarize_execution(config.name, raw)


def wait_for_execution(
    execution_id: str,
    *,
    timeout: float = 900.0,
    poll_interval: float = 5.0,
    on_poll: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Poll one execution until it reaches a terminal status.

    Modeled on `tools/smart_connectors/authoring/sample.py`'s
    `generate_output_sample`: one `KizenClient` held open for the whole loop
    (not re-opened per poll — that would also re-run `load_env_config()` on
    every poll), `deadline = time.monotonic() + timeout`, `time.sleep
    (poll_interval)` between polls. Returns `timed_out: bool` rather than
    raising on timeout — the CLI layer decides the exit code.

    `timeout=0` means no deadline (poll until terminal); a negative value is
    a usage error, as is a non-positive `poll_interval` (zero would spin a
    real hot loop against the API).

    Terminal detection is an **allowlist** — `_TERMINAL_EXECUTION_STATUSES`,
    drawn from the live `AutomationExecutionStatusEnum` schema (2026-12-08;
    `blocked` is non-terminal) —
    not a blocklist of statuses this repo happens to have seen. An
    unrecognized status keeps polling rather than being treated as done or
    stuck: on a real 9-step chain, queue latency between steps measured ~60s
    to over 10 minutes, and a naive wait that ended on any unfamiliar status
    wrongly declared two runs "stalled" that later completed fine. Reproducing
    that bug here — by only stopping on values already known-terminal — is
    exactly what this loop is for.

    A poll that raises `KizenAPIError` for a transient reason (a network
    error, or a 5xx) is retried rather than aborting the wait outright — up
    to `MAX_CONSECUTIVE_POLL_ERRORS` in a row — so a single dropped
    connection over up to ~180 polls doesn't read as "the run failed" one
    layer below the bug this item exists to fix. A 4xx (e.g. the execution_id
    is wrong) is not transient and is raised immediately.

    `on_poll`, if given, is called once per successful poll (including the
    first, before the loop even starts waiting) with the same summary shape
    `get_execution()` returns, plus `polls` — the running poll count. This is
    the one hook BCLI-021 needed to stream step status and logs while a wait
    is in progress; it does not change the deadline math, the terminal-status
    allowlist, or the return shape above. Default `None` is a no-op, so an
    existing caller (`runs view --wait`) that never passes it is unaffected.
    An `on_poll` that raises is not caught here — a raising callback aborts
    the wait, the same as a non-transient error from this loop's own poll
    would. `_RunStream` (`cli/automations.py`), the one real caller today,
    is the one responsible for tolerating its own transient failures before
    they ever reach this point, using the same retry shape as the poll above.
    """
    if timeout < 0:
        raise ValueError(f"timeout must be >= 0 (0 = no deadline), got {timeout!r}")
    if poll_interval <= 0:
        raise ValueError(f"poll_interval must be > 0, got {poll_interval!r}")

    config = load_env_config()
    with KizenClient(config) as client:
        raw = auto_api.get_execution(client, execution_id)
        deadline = None if timeout == 0 else time.monotonic() + timeout
        polls = 1
        consecutive_errors = 0
        if on_poll is not None:
            on_poll({**_summarize_execution(config.name, raw), "polls": polls})
        while raw.get("status") not in _TERMINAL_EXECUTION_STATUSES:
            if deadline is not None and time.monotonic() >= deadline:
                break
            time.sleep(poll_interval)
            try:
                raw = auto_api.get_execution(client, execution_id)
            except KizenAPIError as exc:
                if exc.status_code and exc.status_code < 500:
                    raise
                consecutive_errors += 1
                if consecutive_errors > MAX_CONSECUTIVE_POLL_ERRORS:
                    raise
                continue
            consecutive_errors = 0
            polls += 1
            if on_poll is not None:
                on_poll({**_summarize_execution(config.name, raw), "polls": polls})

    summary = _summarize_execution(config.name, raw)
    summary["timed_out"] = raw.get("status") not in _TERMINAL_EXECUTION_STATUSES
    summary["polls"] = polls
    return summary


def start_and_wait(
    api_name: str,
    record_id: str | None = None,
    *,
    client_id: str | None = None,
    variables: dict[str, Any] | None = None,
    wait: bool = True,
    timeout: float = 900.0,
    poll_interval: float = 5.0,
    on_poll: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Trigger an automation and, unless ``wait=False``, block until its
    execution reaches a terminal status — `start_automation()` and
    `wait_for_execution()` composed, not a third poll loop.

    ``wait=False`` returns exactly `start_automation()`'s dict, unchanged
    (the no-`--wait` byte-for-byte requirement `cli/automations.py` relies
    on). ``wait=True`` adds `status`, `timed_out`, and `polls` from
    `wait_for_execution()`'s summary on top of `start_automation()`'s own
    keys (`execution_id`, `record_id`, `client_id`, `variable_overrides`,
    `raw`) — `raw` stays the `/start` response, not overwritten by the
    execution GET's `raw`, so callers keep both without a naming collision.
    A wait that ends on a terminal status also adds `return_values`, by
    variable name, when the run returned any.
    """
    result = start_automation(
        api_name, record_id, client_id=client_id, variables=variables
    )
    if not wait:
        return result

    execution_id = result.get("execution_id")
    if not execution_id:
        # Started, but the response carried no execution id (see
        # start_automation's own "no execution ID in response" fallback) —
        # nothing to wait on.
        return result

    summary = wait_for_execution(
        execution_id,
        timeout=timeout,
        poll_interval=poll_interval,
        on_poll=on_poll,
    )
    out = {
        **result,
        "status": summary.get("status"),
        "timed_out": summary.get("timed_out"),
        "polls": summary.get("polls"),
    }
    if not summary.get("timed_out"):
        returned = get_execution_return_values(execution_id)
        if returned:
            out["return_values"] = returned
    return out


def get_execution_return_values(execution_id: str) -> dict[str, Any] | None:
    """What a run returned to a caller, by variable name: each value's
    `data_type`, `raw_value` and `display_value`. None for a run that
    returns nothing."""
    with KizenClient(load_env_config()) as client:
        raw = auto_api.get_execution_return_values(client, execution_id)
    return raw.get("return_values")


def list_executions(api_name: str, limit: int | None = 25) -> list[dict[str, Any]]:
    """Return recent executions for an automation, looked up by api_name.

    `limit=None` returns every run.
    """
    config = load_env_config()
    with KizenClient(config) as client:
        listing = auto_api.list_automations(client)
        match = next((a for a in listing if a.get("api_name") == api_name), None)
        if match is None:
            raise LookupError(f"no automation with api_name '{api_name}'")
        raw = auto_api.list_executions(client, match["id"], limit=limit)
    out = []
    for r in raw:
        record = r.get("record") or {}
        automation = r.get("automation") or {}
        # The list item shape (AutomationExecutionList) uses start_time /
        # completed, NOT the `created`/`updated` of the single-run detail —
        # reading `created` here always produced a blank started_at.
        out.append(
            {
                "execution_id": r.get("id"),
                "status": r.get("status"),
                "automation_api_name": automation.get("api_name") or api_name,
                "record_id": record.get("id"),
                "started_at": r.get("start_time"),
                "finished_at": r.get("completed"),
                "debug_mode": r.get("debug_mode"),
            }
        )
    return out


def get_execution_history(execution_id: str) -> list[dict[str, Any]]:
    """Return step-by-step history for one automation execution."""
    config = load_env_config()
    with KizenClient(config) as client:
        entries = auto_api.get_execution_history(client, execution_id)
    out = []
    for e in entries:
        # A history row is either a trigger firing or a step executing; the
        # human-readable type/description live in that nested ActionLight,
        # not at the row top level (the old flat reads always came back None).
        trigger = e.get("trigger") or {}
        step = e.get("step") or {}
        source = trigger if trigger else step
        out.append(
            {
                # The history row's own id — needed to call `runs debug-step
                # --history` on it. Previously dropped, so that flag's own
                # help text ("from `runs view`") pointed at a value `runs
                # view` had no way to actually surface.
                "id": e.get("id"),
                "kind": "trigger" if trigger else "step",
                "type": source.get("type"),
                "description": source.get("description"),
                "status": e.get("status"),
                # execution_time_ms is the step's wall-clock duration; created
                # ≈ when it started, updated ≈ when it finished.
                "duration_ms": e.get("execution_time_ms"),
                "started_at": e.get("created"),
                "finished_at": e.get("updated"),
                "error": e.get("error") or e.get("error_description"),
                "detailed_log": e.get("detailed_log"),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Execution control — pause/resume/cancel/skip-and-resume/debug-*. Runtime
# actions on an execution's own state (not a schema mutation), so no
# plan/preview gate; the CLI confirms every verb but pause (`kizen docs show
# operating`, rule 3). Which verbs are confirmed live: `kizen docs show
# automation-runtime`, § Controlling a run.
# ---------------------------------------------------------------------------


def _execution_status_action(execution_id: str, action: Any) -> dict[str, Any]:
    """Shared before/after wrapper for pause/resume/cancel: fetch the
    execution, run `action(client, execution_id, body)`, re-fetch to report
    the resulting status (the action endpoints themselves return no useful
    body)."""
    config = load_env_config()
    with KizenClient(config) as client:
        before = auto_api.get_execution(client, execution_id)
        body = auto_api.execution_action_body(before)
        action(client, execution_id, body)
        after = auto_api.get_execution(client, execution_id)
    return {
        "env": config.name,
        "execution_id": execution_id,
        "status_before": before.get("status"),
        "status_after": after.get("status"),
    }


def pause_execution(execution_id: str) -> dict[str, Any]:
    """Pause a running automation execution."""
    return _execution_status_action(execution_id, auto_api.pause_execution)


def resume_execution(execution_id: str) -> dict[str, Any]:
    """Resume a paused automation execution."""
    return _execution_status_action(execution_id, auto_api.resume_execution)


def cancel_execution(execution_id: str) -> dict[str, Any]:
    """Cancel an automation execution. Irreversible."""
    return _execution_status_action(execution_id, auto_api.cancel_execution)


def skip_and_resume_execution(
    execution_id: str, skip_step_id: str, continue_with_branch: str | None = None
) -> dict[str, Any]:
    """Resume an execution paused on a step failure by skipping that step."""
    config = load_env_config()
    with KizenClient(config) as client:
        before = auto_api.get_execution(client, execution_id)
        auto_api.skip_and_resume_execution(
            client, execution_id, skip_step_id, continue_with_branch
        )
        after = auto_api.get_execution(client, execution_id)
    return {
        "env": config.name,
        "execution_id": execution_id,
        "status_before": before.get("status"),
        "status_after": after.get("status"),
    }


def debug_sendit(execution_id: str) -> dict[str, Any]:
    """Run a debug-mode execution to completion."""
    return _execution_status_action(execution_id, auto_api.debug_sendit)


def debug_rerun(execution_id: str, step_id: str) -> dict[str, Any]:
    """Re-execute one step of an execution; no subsequent steps scheduled."""
    config = load_env_config()
    with KizenClient(config) as client:
        result = auto_api.debug_rerun(client, execution_id, step_id)
    return {
        "env": config.name,
        "execution_id": execution_id,
        "step_id": step_id,
        "result": result,
    }


def debug_restart(execution_id: str, step_id: str) -> dict[str, Any]:
    """Restart an execution from a step; subsequent steps ARE scheduled."""
    config = load_env_config()
    with KizenClient(config) as client:
        result = auto_api.debug_restart(client, execution_id, step_id)
    return {
        "env": config.name,
        "execution_id": execution_id,
        "step_id": step_id,
        "result": result,
    }


def debug_step(
    execution_id: str,
    action: str,
    history_id: str,
    continue_with_branch: str | None = None,
) -> dict[str, Any]:
    """Skip or execute one step of a debug-mode execution."""
    config = load_env_config()
    with KizenClient(config) as client:
        result = auto_api.debug_step(
            client, execution_id, action, history_id, continue_with_branch
        )
    return {
        "env": config.name,
        "execution_id": execution_id,
        "history_id": history_id,
        "result": result,
    }


# ---------------------------------------------------------------------------
# Diagnostics — modification history / failure history, per automation.
# Confirmed live (2026-07-22).
# ---------------------------------------------------------------------------


def get_modification_history(
    api_name: str,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    event_type: list[str] | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    """Return an automation's modification history (who changed what, when)."""
    config = load_env_config()
    with KizenClient(config) as client:
        return auto_api.get_modification_history(
            client,
            api_name,
            date_from=date_from,
            date_to=date_to,
            event_type=event_type,
            search=search,
        )


def get_failures_history(api_name: str) -> list[dict[str, Any]]:
    """Return an automation's execution failure history."""
    config = load_env_config()
    with KizenClient(config) as client:
        return auto_api.get_failures_history(client, api_name)
