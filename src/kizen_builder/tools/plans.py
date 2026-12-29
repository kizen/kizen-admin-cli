"""Plan + apply scaffolding.

Mutations always go through a two-step round-trip:

1. A ``plan_*`` tool produces a :class:`Plan` describing the operations
   that *would* run, without touching Kizen. Plans are JSON-serializable
   and held in conversation context — there is no on-disk plan store.
2. The user reviews and approves.
3. :func:`apply_plan` walks the operations and executes each against the
   target env's API, returning a structured result list.

A plan records the env label and ``business_id`` it was built against.
:func:`apply_plan` refuses a plan whose ``business_id`` differs from the
profile the current folder resolves to (:func:`resolve_apply_target`).
"""

from __future__ import annotations

import csv
import hashlib
import io
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from kizen_builder import output as out
from kizen_builder.api import activities as act_api
from kizen_builder.api import automations as auto_api
from kizen_builder.api import business as business_api
from kizen_builder.api import custom_objects as co_api
from kizen_builder.api import dashboards as dash_api
from kizen_builder.api import files as files_api
from kizen_builder.api import forms as forms_api
from kizen_builder.api import layouts as layout_api
from kizen_builder.api import mcp_servers as mcp_api
from kizen_builder.api import permissions as perm_api
from kizen_builder.api import pipelines as pipelines_api
from kizen_builder.api import plugins as plugins_api
from kizen_builder.api import records as records_api
from kizen_builder.api import saved_views as sv_api
from kizen_builder.api import service_accounts as sa_api
from kizen_builder.api import team as team_api
from kizen_builder.api import toolbar_templates as tt_api
from kizen_builder.api.client import KizenAPIError, KizenClient
from kizen_builder.config import EnvConfig, load_env_config
from kizen_builder.tools.bulk_actions import poll_until, wait_for_bulk_action
from kizen_builder.tools.permissions import LEVELS


class PlanError(ValueError):
    """Raised when planning fails because the input doesn't match live state."""


def is_not_found(exc: Exception) -> bool:
    """A failed lookup or an HTTP 404. A 401 or a 5xx is not a miss."""
    return isinstance(exc, LookupError) or (
        isinstance(exc, KizenAPIError) and exc.status_code == 404
    )


def fetch_existing[T](kind: str, ident: str, fetch: Callable[[], T]) -> T:
    """Read the thing a plan changes. A miss becomes a ``PlanError``; any other
    API error propagates as itself."""
    try:
        return fetch()
    except (LookupError, KizenAPIError) as e:
        if not is_not_found(e):
            raise
        raise PlanError(f"{kind} '{ident}' not found: {e}") from e


def copy_name_preview(source_name: str | None, name: str | None) -> str:
    """The ``new_name`` a duplicate plan previews: ``name``, or the server's own."""
    return name or f"server default: '{source_name} (copy #N)'"


Action = Literal["create", "update", "delete", "duplicate", "upsert", "apply", "skip"]
Kind = Literal[
    "object",
    "category",
    "field",
    "field_option",
    "automation",
    "automation_message",
    "email_template",
    "automation_folder",
    "dashboard",
    "dashlet",
    "mcp_server",
    "layout",
    "record",
    "activity",
    "activity_field",
    "activity_field_option",
    "scheduled_activity",
    "stage",
    "record_move",
    "record_archive",
    "record_unarchive",
    "form",
    "form_field",
    "form_field_option",
    "survey",
    "survey_field",
    "survey_field_option",
    "role",
    "team_member",
    "permission_group",
    "service_account",
    "permission_setting",
    "filter_group",
    "quick_filter",
    "column_template",
    "record_bulk_field_value",
    "record_import",
    "toolbar_template",
    "business_variable",
    "app_asset",
]

# Forms and surveys are structurally identical — one op-kind pair
# ("form"/"survey" etc.) each maps to the same shared api.forms functions
# with a different base path baked in here.
_FORM_LIKE_BASE_PATHS: dict[str, str] = {
    "form": "/api/forms",
    "survey": "/api/surveys",
}


class PlanOperation(BaseModel):
    """One API call that a plan will perform.

    ``preview`` is a human-readable summary used when showing the plan in
    chat. ``payload`` is the actual JSON the API call will receive. Both
    are kept on the plan so the user can see *both* the high-level intent
    and the literal wire body.
    """

    model_config = ConfigDict(extra="forbid")

    action: Action
    kind: Kind
    key: str = Field(
        description=(
            "Human-readable identifier for the entity, e.g. "
            "'conditions.severity_score' for a field, "
            "'condition_severity_alert' for an automation."
        )
    )
    preview: dict[str, Any] = Field(
        default_factory=dict,
        description="Summary of what's changing. Shown to the user.",
    )
    payload: dict[str, Any] = Field(
        default_factory=dict,
        description="Exact API request body.",
    )
    existing_uuid: str | None = Field(
        default=None,
        description=(
            "For update/skip ops: the server UUID we're targeting. "
            "Set during planning by looking up live state."
        ),
    )
    parent_object_uuid: str | None = Field(
        default=None,
        description=(
            "For category/field ops: the UUID of the parent custom object. "
            "Resolved during planning."
        ),
    )
    deferred_parent_object_key: str | None = Field(
        default=None,
        description=(
            "If set, the parent object UUID is unknown at plan time and must "
            "be resolved at apply time from the result of an earlier op in the "
            "same plan whose ``key`` matches this value. Useful when an "
            "object is being created in the same plan that creates its "
            "categories or fields."
        ),
    )
    deferred_category_key: str | None = Field(
        default=None,
        description=(
            "Same idea as deferred_parent_object_key but for the field's "
            "category. The resolved server UUID is written into "
            "``payload['category']`` before the API call."
        ),
    )


class Plan(BaseModel):
    """A bundle of operations that produce a coherent change in one env."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="Short hash that uniquely identifies this plan.")
    env: str = Field(
        description=(
            "Profile label the plan was built under. Display only; "
            "``business_id`` is what apply checks."
        )
    )
    business_id: str | None = Field(
        default=None,
        description=(
            "Business the plan was built against. ``None`` on plans saved by "
            "a CLI that predates the field."
        ),
    )
    summary: str = Field(description="One-line description of what this plan does.")
    operations: list[PlanOperation] = Field(default_factory=list)

    @classmethod
    def build(
        cls,
        env: str,
        summary: str,
        operations: list[PlanOperation],
        business_id: str | None = None,
    ) -> Plan:
        """Construct a plan with a deterministic id derived from contents.

        The id is short (8 hex chars) and only used for display and decision-log
        cross-referencing; it doesn't have to be globally unique.
        ``business_id`` defaults to the active profile's, which is the one the
        planner just read live state from.
        """
        h = hashlib.sha1()
        h.update(env.encode())
        h.update(summary.encode())
        for op in operations:
            h.update(op.model_dump_json().encode())
        h.update(
            str(time.time_ns()).encode()
        )  # nudge so identical plans differ across runs
        return cls(
            id=h.hexdigest()[:8],
            env=env,
            business_id=business_id or load_env_config().business_id,
            summary=summary,
            operations=operations,
        )


class OperationResult(BaseModel):
    """Outcome of executing one operation."""

    model_config = ConfigDict(extra="forbid")

    key: str
    kind: Kind
    action: Action
    # "adjusted": the write succeeded but the server normalized the value
    # away from what was requested (e.g. a cross-field rule) — not a
    # failure, just not exact. Excluded from all_ok the same as "ok".
    status: Literal["ok", "failed", "skipped", "adjusted"]
    server_uuid: str | None = None
    message: str | None = None
    raw: dict[str, Any] | None = None
    # Automation create/update: each spec step key → the key a read gives it.
    step_keys: dict[str, str] | None = Field(default=None, exclude_if=lambda v: not v)


class ApplyResult(BaseModel):
    """Outcome of applying a whole plan."""

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    env: str
    results: list[OperationResult]

    @property
    def all_ok(self) -> bool:
        return all(r.status in ("ok", "skipped", "adjusted") for r in self.results)


# ---------------------------------------------------------------------------
# Apply orchestrator
# ---------------------------------------------------------------------------


def resolve_apply_target(plan: Plan) -> EnvConfig:
    """Return the profile ``plan`` may be applied to, or raise :class:`PlanError`.

    The resolved profile's ``business_id`` must equal the plan's. A plan saved
    before ``business_id`` was recorded falls back to matching the profile name.
    """
    config = load_env_config()
    remedy = f"Re-plan here, or run from the folder pinned to '{plan.env}'."
    if plan.business_id is not None:
        if plan.business_id != config.business_id:
            raise PlanError(
                f"plan {plan.id} was built for '{plan.env}' "
                f"(business_id {plan.business_id}), but this folder resolves to "
                f"profile '{config.name}' (business_id {config.business_id}). "
                f"{remedy}"
            )
    elif plan.env.lower() != config.name.lower():
        raise PlanError(
            f"plan {plan.id} records no business_id and was built for "
            f"'{plan.env}', but this folder resolves to profile '{config.name}'. "
            f"{remedy}"
        )
    return config


def apply_plan(plan: Plan) -> ApplyResult:
    """Execute every operation in ``plan`` against the business it was built for.

    Raises :class:`PlanError` before any request if the resolved profile is a
    different business (see :func:`resolve_apply_target`).

    Operations run sequentially in the order they appear. Any single op's
    failure — an API error or an internal error like a malformed op — is
    recorded as a failed :class:`OperationResult` and the batch continues, so
    the caller always gets a complete report (rather than a traceback and a
    half-applied plan). Two kinds of cross-op coordination:

    * **Parent-failure guard** — if an op fails (or is skipped because its
      own parent failed), any later op whose ``key`` is prefixed by the
      failed op's key is skipped with an explanatory message. Catches the
      common "create object → create field on it" → object failed case.
    * **Deferred refs** — an op may reference an earlier op's server UUID
      via ``deferred_parent_object_key`` / ``deferred_category_key``. The
      executor reads ``results_by_key`` and patches the URL/payload before
      dispatching. Useful when an object is being created in the same
      plan that creates its categories or fields.
    """
    config = resolve_apply_target(plan)
    failed_keys: set[str] = set()
    results: list[OperationResult] = []
    results_by_key: dict[str, str] = {}  # op key → server UUID

    with KizenClient(config) as client:
        for op in plan.operations:
            # Parent-failure guard: skip if a prefix of the key is in failed_keys
            # OR if a deferred ref points at a failed op.
            blocked_by = _blocked_by(op, failed_keys)
            if blocked_by:
                results.append(
                    OperationResult(
                        key=op.key,
                        kind=op.kind,
                        action=op.action,
                        status="skipped",
                        message=f"blocked by failed op '{blocked_by}'",
                    )
                )
                failed_keys.add(op.key)
                continue

            # Resolve deferred refs from prior results
            try:
                resolved_op = _resolve_deferred_refs(op, results_by_key)
            except KeyError as e:
                results.append(
                    OperationResult(
                        key=op.key,
                        kind=op.kind,
                        action=op.action,
                        status="failed",
                        message=f"unresolved deferred ref: {e}",
                    )
                )
                failed_keys.add(op.key)
                continue

            try:
                resp = _execute(client, resolved_op)
            except KizenAPIError as e:
                results.append(
                    OperationResult(
                        key=op.key,
                        kind=op.kind,
                        action=op.action,
                        status="failed",
                        message=str(e),
                        raw=e.body if isinstance(e.body, dict) else None,
                    )
                )
                failed_keys.add(op.key)
                continue
            except Exception as e:  # noqa: BLE001
                # A non-API failure mid-batch (e.g. an internal PlanError from a
                # malformed op, or an unexpected error) must not abort the whole
                # apply and leave a half-applied plan with no report. Record it
                # as a failed op and carry on — the parent-failure guard still
                # skips anything downstream that depended on it.
                results.append(
                    OperationResult(
                        key=op.key,
                        kind=op.kind,
                        action=op.action,
                        status="failed",
                        message=f"{type(e).__name__}: {e}",
                    )
                )
                failed_keys.add(op.key)
                continue

            server_uuid = resp.get("id") if isinstance(resp, dict) else None
            if server_uuid:
                results_by_key[op.key] = server_uuid
            message = None
            status: Literal["ok", "failed", "skipped", "adjusted"] = (
                "ok" if op.action != "skip" else "skipped"
            )
            if op.kind == "record_import":
                status, message = _record_import_outcome(resp)
                if status == "failed":
                    failed_keys.add(op.key)
            elif (
                op.action == "upsert" and isinstance(resp, dict) and resp.get("action")
            ):
                message = resp["action"]  # "created" or "updated"
            elif (
                op.kind == "object"
                and op.action == "create"
                and isinstance(resp, dict)
                and resp.get("name")
            ):
                # Kizen derives the api_name; a slug collision adds a random
                # suffix the plan couldn't predict (confirmed live 2026-10-14).
                message = f"api_name {resp['name']}"
                if resp["name"] != op.key:
                    message += f" (the plan predicted {op.key})"
            elif (
                op.kind == "service_account"
                and op.action == "create"
                and isinstance(resp, dict)
            ):
                message = (
                    f"api_name {resp.get('api_name')}; Kizen issued an API key, "
                    "which the CLI does not show"
                )
                predicted = op.preview.get("predicted api_name")
                if predicted and resp.get("api_name") != predicted:
                    message += f" (the plan predicted {predicted})"
            elif op.kind == "record_archive" and isinstance(resp, dict):
                # Counts ids sent, not records archived (confirmed live
                # 2026-09-28: an already-archived id still counts).
                message = f"{resp.get('number_archived', 0)} id(s) accepted"
            elif (
                op.kind == "permission_setting"
                and op.payload.get("mode") == "object_update"
                and isinstance(resp, dict)
            ):
                # object-update silently corrects the level it's given instead
                # of 4xx-ing, and reports it in the response body — but there
                # are two different reasons, and only one is a failure:
                #
                # 1. The control had no entry in the group at plan time
                #    (`control_present=False` — set in `_setting_op`). Insert
                #    always lands at "none" regardless of what was asked, a
                #    follow-up apply doesn't change that, and nothing the
                #    caller wanted happened. Genuine failure.
                # 2. The control was already present — a *legal* write that a
                #    cross-field rule (e.g. `associated_records >= all_records`)
                #    then normalized based on the group's final state, which
                #    this planner doesn't simulate (see docs/specs/
                #    permission-group.md). The write succeeded; it just didn't
                #    land exactly where asked. Not a failure — reported as
                #    "adjusted" so it doesn't flip `kizen apply`'s exit code.
                requested = op.payload["body"].get("permission_level")
                returned = resp.get("permission_level")
                if (
                    requested is not None
                    and returned is not None
                    and returned != requested
                ):
                    detail = (resp.get("details") or {}).get("message")
                    if op.payload.get("control_present") is False:
                        status = "failed"
                        message = (
                            f"server set permission_level={returned}, requested "
                            f"{requested}" + (f" — {detail}" if detail else "")
                        )
                        failed_keys.add(op.key)
                    else:
                        status = "adjusted"
                        requested_name = LEVELS.get(requested, str(requested))
                        returned_name = LEVELS.get(returned, str(returned))
                        message = (
                            f"requested {requested_name}, server normalized to "
                            f"{returned_name}" + (f" ({detail})" if detail else "")
                        )
            step_keys = None
            if (
                op.kind == "automation"
                and op.action in ("create", "update")
                and isinstance(resp, dict)
            ):
                from kizen_builder.translate import written_step_keys

                step_keys = written_step_keys(op.payload.get("steps") or [], resp)
            results.append(
                OperationResult(
                    key=op.key,
                    kind=op.kind,
                    action=op.action,
                    status=status,
                    server_uuid=server_uuid,
                    message=message,
                    raw=resp if isinstance(resp, dict) else None,
                    step_keys=step_keys,
                )
            )

    return ApplyResult(plan_id=plan.id, env=config.name, results=results)


def _blocked_by(op: PlanOperation, failed_keys: set[str]) -> str | None:
    """Return the key of a failed prior op that should block this one, or None."""
    if op.deferred_parent_object_key and op.deferred_parent_object_key in failed_keys:
        return op.deferred_parent_object_key
    if op.deferred_category_key and op.deferred_category_key in failed_keys:
        return op.deferred_category_key
    # Implicit prefix-based dependency for fields/categories under an object,
    # and for dashlets under a dashboard.
    if (
        op.kind
        in (
            "category",
            "field",
            "dashlet",
            "activity_field",
            "form_field",
            "survey_field",
        )
        and "." in op.key
    ):
        prefix = op.key.split(".", 1)[0]
        if prefix in failed_keys:
            return prefix
    # An object delete waits on its own archive chunks (`<object>#<ids>`).
    if op.kind == "object" and op.action == "delete":
        return min((k for k in failed_keys if k.startswith(f"{op.key}#")), default=None)
    return None


def _resolve_deferred_refs(
    op: PlanOperation, results_by_key: dict[str, str]
) -> PlanOperation:
    """Return ``op`` with deferred refs filled in from prior results.

    Returns a new :class:`PlanOperation` (copies the underlying payload
    where it needs mutation) so the original is left untouched.
    """
    if not (op.deferred_parent_object_key or op.deferred_category_key):
        return op

    new_parent = op.parent_object_uuid
    new_payload = dict(op.payload)

    if op.deferred_parent_object_key:
        if op.deferred_parent_object_key not in results_by_key:
            raise KeyError(op.deferred_parent_object_key)
        new_parent = results_by_key[op.deferred_parent_object_key]

    if op.deferred_category_key:
        if op.deferred_category_key not in results_by_key:
            raise KeyError(op.deferred_category_key)
        new_payload["category"] = results_by_key[op.deferred_category_key]

    return op.model_copy(
        update={"parent_object_uuid": new_parent, "payload": new_payload}
    )


def _execute(client: KizenClient, op: PlanOperation) -> Any:
    """Dispatch one operation to the right API call. Raises on failure."""
    if op.action == "skip":
        return {}  # no-op

    if op.kind == "object":
        if op.action == "create":
            return co_api.create_object(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} object op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            timeout = op.payload.get("wait_for_archive_seconds")
            if timeout is not None:
                _wait_for_no_active_records(client, op.key, timeout)
            return co_api.delete_object(client, op.existing_uuid)
        return co_api.update_object(client, op.existing_uuid, op.payload)

    if op.kind == "category":
        if op.parent_object_uuid is None:
            raise PlanError(
                f"category op '{op.key}' has no parent_object_uuid — planning bug"
            )
        if op.action == "create":
            return co_api.create_category(client, op.parent_object_uuid, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} category op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return co_api.delete_category(
                client, op.parent_object_uuid, op.existing_uuid
            )
        return co_api.update_category(
            client, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind == "field":
        if op.parent_object_uuid is None:
            raise PlanError(
                f"field op '{op.key}' has no parent_object_uuid — planning bug"
            )
        if op.action == "create":
            return co_api.create_field(client, op.parent_object_uuid, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} field op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return co_api.delete_field(client, op.parent_object_uuid, op.existing_uuid)
        return co_api.update_field(
            client, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind == "field_option":
        # parent_object_uuid = object id; payload["field_id"] = field id.
        if op.parent_object_uuid is None:
            raise PlanError(
                f"field_option op '{op.key}' has no parent_object_uuid — planning bug"
            )
        field_id = op.payload.get("field_id")
        if not field_id:
            raise PlanError(
                f"field_option op '{op.key}' has no field_id — planning bug"
            )
        if op.action == "create":
            body = {k: v for k, v in op.payload.items() if k != "field_id"}
            return co_api.add_field_option(
                client, op.parent_object_uuid, field_id, body
            )
        if op.action == "delete":
            if op.existing_uuid is None:
                raise PlanError(
                    f"delete field_option op '{op.key}' has no existing_uuid — planning bug"
                )
            remap_to = op.payload.get("remap_to")
            if remap_to:
                # Move records off the doomed option before it disappears.
                return co_api.replace_field_option(
                    client,
                    op.parent_object_uuid,
                    field_id,
                    op.existing_uuid,
                    {"id": remap_to},
                )
            return co_api.delete_field_option(
                client, op.parent_object_uuid, field_id, op.existing_uuid
            )
        raise PlanError(f"unsupported field_option action '{op.action}'")

    if op.kind == "record":
        # parent_object_uuid carries the object_identifier (api_name or uuid);
        # the records endpoint accepts either in the URL path.
        if op.parent_object_uuid is None:
            raise PlanError(
                f"record op '{op.key}' has no object identifier — planning bug"
            )
        object_identifier = op.parent_object_uuid
        if op.action == "create":
            return records_api.create_record(
                client, object_identifier, op.payload.get("fields", [])
            )
        if op.action == "upsert":
            return records_api.upsert_record(
                client,
                object_identifier,
                op.payload["lookup_value"],
                op.payload.get("fields", []),
                oncreate_unarchive=op.payload.get("oncreate_unarchive"),
                onupdate_archived_conflict=op.payload.get("onupdate_archived_conflict"),
            )
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} record op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "update":
            return records_api.update_record(
                client,
                object_identifier,
                op.existing_uuid,
                op.payload.get("fields", []),
            )
        raise PlanError(f"unsupported record action '{op.action}'")

    if op.kind == "record_archive":
        # parent_object_uuid carries the object's UUID here, not the
        # api_name — the bulk-archive-entity-record endpoint lives under
        # /api/custom-objects, same convention as record_bulk_field_value.
        if op.parent_object_uuid is None or not op.payload.get("record_ids"):
            raise PlanError(
                f"record_archive op '{op.key}' missing object/record ids — planning bug"
            )
        return records_api.archive_records(
            client, op.parent_object_uuid, op.payload["record_ids"]
        )

    if op.kind == "record_unarchive":
        # parent_object_uuid carries the object_identifier (api_name or
        # uuid) here, same convention as kind="record".
        if op.parent_object_uuid is None or op.existing_uuid is None:
            raise PlanError(
                f"record_unarchive op '{op.key}' missing object/record id — planning bug"
            )
        return records_api.unarchive_record(
            client, op.parent_object_uuid, op.existing_uuid
        )

    if op.kind == "automation":
        from kizen_builder.tools.automations import (
            _reconcile_notify_member_message_links,
        )

        if op.action == "create":
            created = auto_api.create_automation(client, op.payload)
            _reconcile_notify_member_message_links(client, created)
            return created
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} automation op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return auto_api.delete_automation(client, op.existing_uuid)
        if op.action == "duplicate":
            return auto_api.duplicate_automation(client, op.existing_uuid, op.payload)
        # The plan builder assembles the full PUT body (server-field merge,
        # variable-id injection, last_revision) so the previewed payload is
        # exactly what gets sent. If last_revision is somehow absent (plan
        # JSON from an older build), update_automation refetches it.
        updated = auto_api.update_automation(
            client,
            op.existing_uuid,
            op.payload,
            last_revision=op.payload.get("last_revision"),
        )
        _reconcile_notify_member_message_links(client, updated)
        return updated

    if op.kind == "automation_message":
        from kizen_builder.api import messages as messages_api

        return messages_api.create_automation_message_from_template(
            client, op.payload["automation_id"], op.payload["template"]
        )

    if op.kind == "email_template":
        from kizen_builder.api import messages as messages_api

        if op.action == "create":
            return messages_api.create_template(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} email_template op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return messages_api.delete_template(client, op.existing_uuid)
        return messages_api.update_template(client, op.existing_uuid, op.payload)

    if op.kind == "automation_folder":
        if op.action == "create":
            return auto_api.create_folder(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} automation_folder op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return auto_api.delete_folder(client, op.existing_uuid)
        return auto_api.update_folder(client, op.existing_uuid, op.payload)

    if op.kind == "dashboard":
        if op.action == "create":
            return dash_api.create_dashboard(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} dashboard op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "duplicate":

            def patch_and_read(copy_id: str) -> dict[str, Any]:
                dash_api.update_dashboard(client, copy_id, op.payload)
                # The PATCH response shows empty role and member grants even
                # when they were saved; the GET shows what was (live 2026-10-16).
                return dash_api.get_dashboard(client, copy_id)

            return _patch_copy(
                dash_api.duplicate_dashboard(client, op.existing_uuid),
                patch_and_read,
                op.payload,
                "only you can see it. Set its name and sharing with `kizen "
                "dashboards update {id}` and a spec of its api_name {api_name}, "
                "the source's sharing_settings (from `kizen dashboards get "
                '<source> --raw`) and "published": false to keep it a draft. '
                "There is no `dashboards delete` yet; to remove it, delete it "
                "in Kizen",
            )
        return dash_api.update_dashboard(client, op.existing_uuid, op.payload)

    if op.kind == "dashlet":
        # parent_object_uuid carries the parent *dashboard* id (resolved from a
        # deferred ref when the dashboard is created in the same plan).
        if op.parent_object_uuid is None:
            raise PlanError(
                f"dashlet op '{op.key}' has no parent dashboard id — planning bug"
            )
        if op.action == "create":
            return dash_api.create_dashlet(client, op.parent_object_uuid, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"update dashlet op '{op.key}' has no existing_uuid — planning bug"
            )
        return dash_api.update_dashlet(
            client, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind == "mcp_server":
        if op.action == "create":
            return mcp_api.create_mcp_server(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} mcp_server op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "update":
            return mcp_api.update_mcp_server(client, op.existing_uuid, op.payload)
        if op.action == "delete":
            mcp_api.delete_mcp_server(client, op.existing_uuid)
            return {}
        raise PlanError(f"unsupported mcp_server action '{op.action}'")

    if op.kind == "layout":
        # Layouts are PUT-replace only (Kizen auto-creates the Standard View).
        # parent_object_uuid = custom object id, existing_uuid = layout id.
        if op.parent_object_uuid is None or op.existing_uuid is None:
            raise PlanError(
                f"layout op '{op.key}' missing object/layout id — planning bug"
            )
        return layout_api.update_layout(
            client, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind == "activity":
        if op.action == "create":
            return act_api.create_activity(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} activity op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return act_api.delete_activity(client, op.existing_uuid)
        if op.action == "duplicate":
            return _patch_copy(
                act_api.duplicate_activity(client, op.existing_uuid),
                lambda copy_id: act_api.update_activity(client, copy_id, op.payload),
                op.payload,
                "rename it with `kizen activities update {id} --name ...` or "
                "remove it with `kizen activities delete {id}`",
            )
        return act_api.update_activity(client, op.existing_uuid, op.payload)

    if op.kind == "scheduled_activity":
        if op.action == "create":
            return act_api.create_scheduled(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} scheduled_activity op '{op.key}' has no existing_uuid "
                "— planning bug"
            )
        if op.action == "update":
            return act_api.update_scheduled(client, op.existing_uuid, op.payload)
        if op.action == "delete":
            return act_api.delete_scheduled(client, op.existing_uuid)
        raise PlanError(f"unsupported scheduled_activity action '{op.action}'")

    if op.kind == "activity_field":
        # parent_object_uuid carries the parent *activity* id (resolved from a
        # deferred ref when the activity is created in the same plan).
        if op.parent_object_uuid is None:
            raise PlanError(
                f"activity_field op '{op.key}' has no parent activity id — planning bug"
            )
        if op.action == "create":
            return act_api.create_activity_field(
                client, op.parent_object_uuid, op.payload
            )
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} activity_field op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return act_api.delete_activity_field(
                client, op.parent_object_uuid, op.existing_uuid
            )
        return act_api.update_activity_field(
            client, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind == "activity_field_option":
        # parent_object_uuid = activity id; payload["field_id"] = field id.
        if op.parent_object_uuid is None:
            raise PlanError(
                f"activity_field_option op '{op.key}' has no parent activity id — planning bug"
            )
        field_id = op.payload.get("field_id")
        if not field_id:
            raise PlanError(
                f"activity_field_option op '{op.key}' has no field_id — planning bug"
            )
        if op.action == "create":
            body = {k: v for k, v in op.payload.items() if k != "field_id"}
            return act_api.add_activity_field_option(
                client, op.parent_object_uuid, field_id, body
            )
        if op.action == "delete":
            if op.existing_uuid is None:
                raise PlanError(
                    f"delete activity_field_option op '{op.key}' has no existing_uuid — planning bug"
                )
            remap_to = op.payload.get("remap_to")
            if remap_to:
                # Unlike the custom-object endpoint, the activities replace call
                # only reassigns records onto ``option_id`` — it leaves the old
                # option in place — so delete it explicitly afterward. (The
                # OpenAPI spec also mislabels the body key as ``id``.)
                act_api.replace_activity_field_option(
                    client,
                    op.parent_object_uuid,
                    field_id,
                    op.existing_uuid,
                    {"option_id": remap_to},
                )
                return act_api.delete_activity_field_option(
                    client, op.parent_object_uuid, field_id, op.existing_uuid
                )
            return act_api.delete_activity_field_option(
                client, op.parent_object_uuid, field_id, op.existing_uuid
            )
        raise PlanError(f"unsupported activity_field_option action '{op.action}'")

    if op.kind == "stage":
        # parent_object_uuid = pipeline object id.
        if op.parent_object_uuid is None:
            raise PlanError(
                f"stage op '{op.key}' has no parent pipeline id — planning bug"
            )
        if op.action == "create":
            return pipelines_api.create_stage(client, op.parent_object_uuid, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} stage op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            new_stage_id = op.payload.get("new_stage_id")
            if not new_stage_id:
                raise PlanError(
                    f"delete stage op '{op.key}' has no new_stage_id — planning bug"
                )
            return pipelines_api.remove_stage(
                client,
                op.parent_object_uuid,
                {"id": op.existing_uuid, "new_stage_id": new_stage_id},
            )
        return pipelines_api.update_stage(
            client, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind == "record_move":
        # parent_object_uuid is the object UUID: the move route answers 500
        # on the api_name (confirmed live 2026-10-30).
        if op.parent_object_uuid is None or op.existing_uuid is None:
            raise PlanError(
                f"record_move op '{op.key}' missing object/record id — planning bug"
            )
        return pipelines_api.move_record(
            client, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind in ("form", "survey"):
        base_path = _FORM_LIKE_BASE_PATHS[op.kind]
        if op.action == "create":
            return forms_api.create_form(client, base_path, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} {op.kind} op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return forms_api.delete_form(client, base_path, op.existing_uuid)
        if op.action == "duplicate":
            return _patch_copy(
                forms_api.duplicate_form(client, base_path, op.existing_uuid),
                lambda copy_id: forms_api.update_form(
                    client, base_path, copy_id, op.payload
                ),
                op.payload,
                f"rename it with `kizen {op.kind}s update {{id}} --name ...` or "
                f"remove it with `kizen {op.kind}s delete {{id}}`",
            )
        return forms_api.update_form(client, base_path, op.existing_uuid, op.payload)

    if op.kind in ("form_field", "survey_field"):
        base_path = _FORM_LIKE_BASE_PATHS[op.kind.rsplit("_", 1)[0]]
        # parent_object_uuid carries the parent form/survey id (resolved from a
        # deferred ref when the object is created in the same plan).
        if op.parent_object_uuid is None:
            raise PlanError(f"{op.kind} op '{op.key}' has no parent id — planning bug")
        if op.action == "create":
            return forms_api.create_form_field(
                client, base_path, op.parent_object_uuid, op.payload
            )
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} {op.kind} op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            return forms_api.delete_form_field(
                client, base_path, op.parent_object_uuid, op.existing_uuid
            )
        return forms_api.update_form_field(
            client, base_path, op.parent_object_uuid, op.existing_uuid, op.payload
        )

    if op.kind in ("form_field_option", "survey_field_option"):
        base_path = _FORM_LIKE_BASE_PATHS[op.kind.rsplit("_", 2)[0]]
        # parent_object_uuid = form/survey id; payload["field_id"] = field id.
        if op.parent_object_uuid is None:
            raise PlanError(f"{op.kind} op '{op.key}' has no parent id — planning bug")
        field_id = op.payload.get("field_id")
        if not field_id:
            raise PlanError(f"{op.kind} op '{op.key}' has no field_id — planning bug")
        if op.action == "create":
            body = {k: v for k, v in op.payload.items() if k != "field_id"}
            return forms_api.add_form_field_option(
                client, base_path, op.parent_object_uuid, field_id, body
            )
        if op.action == "delete":
            if op.existing_uuid is None:
                raise PlanError(
                    f"delete {op.kind} op '{op.key}' has no existing_uuid — planning bug"
                )
            remap_to = op.payload.get("remap_to")
            if remap_to:
                # Mirrors the activities quirk: replace only reassigns records
                # onto the replacement, it doesn't remove the old option, so
                # delete it explicitly afterward.
                forms_api.replace_form_field_option(
                    client,
                    base_path,
                    op.parent_object_uuid,
                    field_id,
                    op.existing_uuid,
                    {"option_id": remap_to},
                )
                return forms_api.delete_form_field_option(
                    client, base_path, op.parent_object_uuid, field_id, op.existing_uuid
                )
            return forms_api.delete_form_field_option(
                client, base_path, op.parent_object_uuid, field_id, op.existing_uuid
            )
        raise PlanError(f"unsupported {op.kind} action '{op.action}'")

    if op.kind == "role":
        if op.action == "create":
            return perm_api.create_role(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} role op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            perm_api.delete_role(client, op.existing_uuid)
            return {}
        return perm_api.update_role(client, op.existing_uuid, op.payload)

    if op.kind == "service_account":
        if op.action == "create":
            return sa_api.create_service_account(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} service_account op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            sa_api.delete_service_account(client, op.existing_uuid)
            return {}
        return sa_api.update_service_account(client, op.existing_uuid, op.payload)

    if op.kind == "team_member":
        team_api.change_team_member_roles(
            client,
            op.payload["team_member_ids"],
            op.payload["role_ids_to_add"],
            op.payload["role_ids_to_remove"],
        )
        return {}

    if op.kind == "permission_group":
        if op.action == "create":
            return perm_api.create_permission_group(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} permission_group op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "delete":
            perm_api.delete_permission_group(client, op.existing_uuid)
            return {}
        # update = rename via PUT (metadata only)
        return perm_api.update_permission_group(client, op.existing_uuid, op.payload)

    if op.kind == "permission_setting":
        # parent_object_uuid carries the target permission-group id (resolved
        # from a deferred ref when the group is created in the same plan).
        group_id = op.parent_object_uuid
        if group_id is None:
            raise PlanError(
                f"permission_setting op '{op.key}' has no group id — planning bug"
            )
        mode = op.payload.get("mode")
        if mode == "object_update":
            return perm_api.object_update_permission(
                client, group_id, op.payload["body"]
            )
        if mode == "section":
            return perm_api.patch_permission_group(client, group_id, op.payload["body"])
        raise PlanError(f"permission_setting op '{op.key}' has unknown mode {mode!r}")

    if op.kind == "record_bulk_field_value":
        if op.parent_object_uuid is None:
            raise PlanError(
                f"record_bulk_field_value op '{op.key}' has no object id — planning bug"
            )
        return co_api.bulk_change_field_value(client, op.parent_object_uuid, op.payload)

    if op.kind == "record_import":
        if op.parent_object_uuid is None:
            raise PlanError(
                f"record_import op '{op.key}' has no object id — planning bug"
            )
        return _execute_record_import(client, op.parent_object_uuid, op.payload)

    if op.kind in ("filter_group", "quick_filter", "column_template"):
        base = {
            "filter_group": sv_api.FILTER_GROUPS_BASE,
            "quick_filter": sv_api.QUICK_FILTERS_BASE,
            "column_template": sv_api.COLUMNS_BASE,
        }[op.kind]
        return _execute_saved_view(client, op, base)

    if op.kind == "toolbar_template":
        if op.action == "create":
            return tt_api.create_toolbar_template(client, op.payload)
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} toolbar_template op '{op.key}' has no existing_uuid "
                "— planning bug"
            )
        if op.action == "delete":
            return tt_api.delete_toolbar_template(client, op.existing_uuid)
        return tt_api.update_toolbar_template(client, op.existing_uuid, op.payload)

    if op.kind == "business_variable":
        return _execute_business_variable(client, op)

    if op.kind == "app_asset":
        # existing_uuid is the business app's install id.
        if op.existing_uuid is None:
            raise PlanError(
                f"{op.action} app_asset op '{op.key}' has no existing_uuid — planning bug"
            )
        if op.action == "create":
            return plugins_api.add_app_asset(client, op.existing_uuid, op.payload)
        if op.action == "delete":
            return plugins_api.remove_app_asset(client, op.existing_uuid, op.payload)
        raise PlanError(
            f"app_asset op '{op.key}' has action '{op.action}'; only create and "
            "delete apply"
        )

    raise ValueError(f"unknown operation kind: {op.kind}")


def _execute_business_variable(client: KizenClient, op: PlanOperation) -> Any:
    """PATCH the business's whole variable list, after checking that no other
    variable changed since planning: the list is a replace, so a stale one
    would undo that change or delete a variable added in between."""
    if op.existing_uuid is None:
        raise PlanError(f"business_variable op '{op.key}' has no business id")
    planned = op.payload["business_variables"]

    def others(variables: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            (v for v in variables if v["api_name"] != op.key), key=lambda v: v["id"]
        )

    live = business_api.list_business_variables(client, op.existing_uuid)
    if others(live) != others(planned):
        raise PlanError(
            "other business variables changed since this plan was built; plan it again"
        )
    saved = business_api.replace_business_variables(client, op.existing_uuid, planned)
    return next((v for v in saved if v["api_name"] == op.key), {})


def _patch_copy(
    copy: dict[str, Any],
    patch: Callable[[str], dict[str, Any]],
    payload: dict[str, Any],
    recovery: str,
) -> dict[str, Any]:
    """PATCH a just-made duplicate with ``payload``, when it has any.

    The form, activity and dashboard ``/duplicate`` endpoints ignore their
    body (confirmed live 2026-10-06), so the name and sharing go on afterwards.
    A failed PATCH leaves the copy behind; the error names it and gives
    ``recovery``, formatted with the copy's ``id`` and ``api_name``.
    """
    if not payload:
        return copy
    try:
        return patch(copy["id"])
    except KizenAPIError as e:
        raise _with_context(
            e,
            f"while updating the copy {copy['id']} (api_name "
            f"{copy.get('api_name')}), which was created; "
            + recovery.format(id=copy["id"], api_name=copy.get("api_name")),
        ) from e


def _with_context(e: KizenAPIError, context: str) -> KizenAPIError:
    return KizenAPIError(e.status_code, f"{e.message} — {context}", body=e.body)


def _wait_for_no_active_records(
    client: KizenClient, object_api_name: str, timeout: float
) -> None:
    """Poll the object's record count every 2 s until it reads 0.

    Bulk archive is asynchronous, and Kizen refuses the object DELETE while
    any record is still active. Raises instead of sending it after ``timeout``.
    The count is a search POST, which the client never retries.
    """
    rerun = f"Re-run kizen objects delete {object_api_name}"
    try:
        remaining, _ = poll_until(
            lambda: records_api.count_records(client, object_api_name),
            lambda n: n == 0,
            timeout=timeout,
        )
    except KizenAPIError as e:
        raise KizenAPIError(
            e.status_code,
            f"{e.message} — while counting records after the archive; the "
            "records are already archived, so the object was not deleted. "
            f"{rerun} to finish",
            body=e.body,
        ) from e
    if remaining != 0:
        raise KizenAPIError(
            0,
            f"{remaining} record(s) still active after {timeout}s; the "
            f"archive may still be running. {rerun}",
        )


def _execute_record_import(
    client: KizenClient, object_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Count, upload the CSV, submit it to the uploader, wait on its progress
    row, read the failure report, and count again.

    The uploader POST is not retried: a second submit would import the rows
    twice. Polling is by the ``status_id`` the uploader returns, never by a
    time window, which picked the previous job when probed live 2026-09-28.
    """
    count_before = records_api.count_records(client, object_id)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / payload["file_name"]
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(payload["header"])
            writer.writerows(payload["rows"])
        uploaded = files_api.upload_file(
            client, path, source=files_api.RECORD_IMPORT, content_type="text/csv"
        )

    file_id = uploaded["id"]
    try:
        submitted = co_api.upload_records(
            client, object_id, {**payload["body"], "s3_object_id": file_id}
        )
    except KizenAPIError as e:
        raise _with_context(
            e,
            f"while submitting file {file_id}; the import may have started, so "
            "check the object before retrying",
        ) from e
    status_id = submitted.get("status_id") if isinstance(submitted, dict) else None
    if not status_id:
        raise KizenAPIError(
            0,
            f"uploader response carried no status_id (file {file_id}); "
            "the import may still be running — check the object before retrying",
            body=submitted,
        )

    try:
        progress = wait_for_bulk_action(client, status_id, timeout=payload["timeout"])
        report_id = (progress.get("failure_report") or {}).get("id")
        row_errors: list[dict[str, Any]] = []
        if report_id:
            content, _ = files_api.download_file(load_env_config(), report_id)
            reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
            for line in reader:
                row_number = (line.get("Row Number") or "").strip()
                row_errors.append(
                    {
                        # The report counts the CSV header as row 1; this is
                        # the 1-based record number in the spec instead.
                        "row": int(row_number) - 1 if row_number.isdigit() else None,
                        "name": line.get("Entity Name") or None,
                        "record_id": line.get("Record ID") or None,
                        "error": line.get("Error Messages")
                        or line.get("Failure Status"),
                    }
                )
        count_after = records_api.count_records(client, object_id)
    except KizenAPIError as e:
        raise _with_context(
            e,
            f"after submitting import job {status_id} (file {file_id}), which "
            "may still be running; check the object before retrying",
        ) from e

    return {
        "status_id": status_id,
        "status": progress.get("status"),
        "timed_out": progress["timed_out"],
        "success_count": progress.get("success_count"),
        "failed_count": progress.get("failed_count"),
        "pending_count": progress.get("pending_count"),
        "row_errors": row_errors,
        "file_id": file_id,
        "failure_report_id": report_id,
        "count_before": count_before,
        "count_after": count_after,
    }


def _record_import_outcome(
    raw: dict[str, Any],
) -> tuple[Literal["ok", "failed"], str]:
    """A record import is ok only if its job completed with nothing failed,
    nothing pending, and no rows in the failure report.

    The report is checked on its own because ``failed_count`` stays 0 when a
    cell fails (the record is created with that field blank).
    """
    errors = raw["row_errors"]
    message = (
        f"{raw['status']}: {raw['success_count']} succeeded, "
        f"{raw['failed_count']} failed, {raw['pending_count']} pending; "
        f"records {raw['count_before']} → {raw['count_after']}"
    )
    if raw["timed_out"]:
        message = f"timed out waiting on {raw['status_id']} ({message})"
    if errors:
        shown = "; ".join(f"#{e['row']} {e['name']}: {e['error']}" for e in errors[:5])
        more = f" (+{len(errors) - 5} more in --json)" if len(errors) > 5 else ""
        message += f". {len(errors)} row error(s): {shown}{more}"
    ok = (
        raw["status"] == "completed"
        and not raw["timed_out"]
        and raw["failed_count"] == 0
        and raw["pending_count"] == 0
        and not errors
    )
    return ("ok" if ok else "failed"), message


def _execute_saved_view(client: KizenClient, op: PlanOperation, base: str) -> Any:
    """Shared dispatch for filter groups / quick filters / column templates —
    identical CRUD + apply-to-* shape, differing only in base path."""
    if op.parent_object_uuid is None:
        raise PlanError(
            f"{op.kind} op '{op.key}' has no parent object id — planning bug"
        )
    if op.action == "create":
        return sv_api.create_saved_view(client, op.parent_object_uuid, base, op.payload)
    if op.existing_uuid is None:
        raise PlanError(
            f"{op.action} {op.kind} op '{op.key}' has no existing_uuid — planning bug"
        )
    if op.action == "delete":
        return sv_api.delete_saved_view(
            client, op.parent_object_uuid, base, op.existing_uuid
        )
    if op.action == "apply":
        target = op.payload.get("target")
        ids = op.payload.get("ids") or []
        if target == "roles":
            return sv_api.apply_to_roles(
                client, op.parent_object_uuid, base, op.existing_uuid, ids
            )
        if target == "users":
            return sv_api.apply_to_users(
                client, op.parent_object_uuid, base, op.existing_uuid, ids
            )
        if target == "permission_groups":
            return sv_api.apply_to_permission_groups(
                client, op.parent_object_uuid, base, op.existing_uuid, ids
            )
        raise PlanError(f"apply {op.kind} op '{op.key}' has unknown target {target!r}")
    return sv_api.update_saved_view(
        client, op.parent_object_uuid, base, op.existing_uuid, op.payload
    )


# ---------------------------------------------------------------------------
# JSON helpers (CLI uses these to round-trip plans through stdin/stdout)
# ---------------------------------------------------------------------------


def plan_to_json(plan: Plan) -> str:
    return out.dumps_json(plan.model_dump(mode="json"))


def plan_from_json(text: str) -> Plan:
    return Plan.model_validate_json(text)


_RAW_SCALARS = (str, int, float, bool, type(None))


def result_to_json(result: ApplyResult, *, full: bool = False) -> str:
    """The apply result as JSON. Unless ``full``, each ``raw`` keeps only the
    server response's top-level scalar values, and a result that lost any
    nested value says so with ``raw_trimmed: true``. A failed result keeps its
    whole ``raw``: that's the error body, and its field-level errors are often
    nested. ``full`` keeps every key, empty ones included."""
    data = result.model_dump(mode="json")
    if not full:
        for r in data["results"]:
            raw = r["raw"]
            if raw is None or r["status"] == "failed":
                continue
            kept = {k: v for k, v in raw.items() if isinstance(v, _RAW_SCALARS)}
            if len(kept) < len(raw):
                r["raw"] = kept
                r["raw_trimmed"] = True
    return out.dumps_json(data, prune=not full)
