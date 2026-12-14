"""Plan creation/update/duplication for dashboards / homepages and their dashlets.

Dashboards follow the passthrough model: the dashlet ``config`` surface is wide
and largely undocumented, so a spec carries ``config``/``layout`` opaquely
(copy them from a live dashlet via ``kizen dashboards get <id> -o json --raw``).
Only the envelope (name, api_name, type, sharing) is typed. The one exception
is a filter spec in ``config.filters``, compiled against the dashlet's object.

A create plan is one ``dashboard`` op followed by one ``dashlet`` op per
dashlet; the dashlet ops carry ``deferred_parent_object_key`` pointing at the
dashboard op's key, so the apply orchestrator injects the new dashboard id as
each dashlet's parent (reusing the same machinery objects/fields use).
"""

from __future__ import annotations

import uuid
from typing import Any

from kizen_builder.config import load_env_config
from kizen_builder.models.spec import DashboardDef, DashletDef
from kizen_builder.tools.dashboards import (
    compile_filters,
    default_sharing_settings,
    get_dashboard_detail,
    is_filter_spec,
    list_dashboards,
    normalize_sharing_settings,
)
from kizen_builder.tools.dashlet_templates import FILTERABLE_TYPES_TEXT
from kizen_builder.tools.plans import (
    Plan,
    PlanError,
    PlanOperation,
    copy_name_preview,
    fetch_existing,
)
from kizen_builder.utils import is_uuid

# Kizen refuses an entity_type=custom_object dashlet (table_of_records/
# field_breakdown/field_sum/pivot_table/field_range_breakdown) only on a
# generic_dashboard: its custom-object config validator raises "Cannot create
# Custom Object Dashlet for generic Dashboards" when the dashboard
# is_generic_dashboard. A homepage or the object's chart_group takes them.
# Read from the Kizen web app source, 2026-12-10. Catch it at plan time
# instead of on apply.
_CUSTOM_OBJECT_DASHLET_ON_GENERIC_MSG = (
    "dashlet '{name}' has entity_type=custom_object, which Kizen refuses on "
    "a 'generic_dashboard'{defaulted}. Put it on a 'homepage' or on its "
    "object's 'chart_group', or drop this dashlet."
)


def _check_no_custom_object_dashlets_on_generic(
    dash_type: str | None, dashlets: list[DashletDef], *, type_defaulted: bool = False
) -> None:
    """Refuse a custom-object dashlet on a ``generic_dashboard``, as the API
    would on apply. ``type_defaulted`` says the spec left ``type`` out, so the
    message can say where the ``generic_dashboard`` came from."""
    if dash_type != "generic_dashboard":
        return
    for dl in dashlets:
        if (dl.config or {}).get("entity_type") == "custom_object":
            raise PlanError(
                _CUSTOM_OBJECT_DASHLET_ON_GENERIC_MSG.format(
                    name=dl.name or _DEFAULT_DASHLET_NAME,
                    defaulted=" (the default when the spec omits type)"
                    if type_defaulted
                    else "",
                )
            )


# On a chart_group, DashletSerializer._validate_custom_object fills a
# dashlet's null custom_object with the chart group's, and 400s with "All the
# dashlets belong to the same Custom Object which is defined by the Chart
# Group itself" when a set one differs. Read from the Kizen web app source,
# 2026-12-10. Only the dashlet's top-level custom_object is compared, as the
# server does; config.object_id isn't. On update the server checks against the
# persisted dashboard, whose type and custom_object an update can't change
# (DashboardSerializer.update drops both), so the planner uses the live ones.
_CHART_GROUP_DASHLET_OBJECT_MSG = (
    "dashlet '{name}' has custom_object {dashlet_object}, but every dashlet "
    "on a chart_group belongs to the chart group's object ({group_object}). "
    "Leave custom_object out to get the chart group's, or set it to that."
)


def _same_object(a: str, b: str) -> bool:
    """Whether two object references name the same object: as UUIDs when both
    parse (case and hyphens don't matter), else as strings."""
    if is_uuid(a) and is_uuid(b):
        return uuid.UUID(a) == uuid.UUID(b)
    return a == b


def _check_chart_group_dashlet_objects(
    dash_type: str | None, group_object: str | None, dashlets: list[DashletDef]
) -> None:
    if dash_type != "chart_group":
        return
    for dl in dashlets:
        if dl.custom_object is None:
            continue
        if group_object is None or not _same_object(dl.custom_object, group_object):
            raise PlanError(
                _CHART_GROUP_DASHLET_OBJECT_MSG.format(
                    name=dl.name or _DEFAULT_DASHLET_NAME,
                    dashlet_object=dl.custom_object,
                    group_object=group_object or "none set",
                )
            )


# The API requires a ``type`` on create (DashboardSerializer.validate); this
# is the one the UI's "Add dashboard" sends.
_DEFAULT_DASHBOARD_TYPE = "generic_dashboard"

# The API requires a dashlet name and has no default (Dashlet.name is a plain
# TextField), so a new dashlet whose spec has none gets this one.
_DEFAULT_DASHLET_NAME = "[default]"


def _check_new_dashlets_have_config(new_dashlets: list[tuple[int, DashletDef]]) -> None:
    """Refuse at plan time what the API would 400 mid-apply: a dashlet create
    without ``config``, which ``DashletSerializer`` requires."""
    for i, dl in new_dashlets:
        if dl.config is None:
            raise PlanError(
                f"dashlet '{_dashlet_label(dl, i)}': config is required to "
                "create a dashlet"
            )


def _dashboard_payload(d: DashboardDef) -> dict[str, Any]:
    """The create body: only what the spec sets, plus the two values the API
    needs that a spec may leave out — ``type`` and ``sharing_settings``.

    An omitted ``type`` is ``generic_dashboard``, the UI's "Add dashboard".
    Omitted sharing is ``default_sharing_settings()``, the UI's private
    default. An explicit sharing block might be copied from `dashboards get
    --raw` (read-shape {id, display_name} objects), so it's normalized to bare
    UUIDs. Everything else omitted is left to the server: ``style_settings``
    becomes ``{}``, ``hidden`` and ``published`` false.
    """
    sharing = (
        normalize_sharing_settings(d.sharing_settings)
        if d.sharing_settings
        else default_sharing_settings()
    )
    payload: dict[str, Any] = {
        "name": d.name,
        "api_name": d.api_name,
        "type": d.type or _DEFAULT_DASHBOARD_TYPE,
        "sharing_settings": sharing,
    }
    for key, value in (
        ("custom_object", d.custom_object),
        ("hidden", d.hidden),
        ("published", d.published),
        ("style_settings", d.style_settings),
    ):
        if value is not None:
            payload[key] = value
    return payload


def _dashlet_config(dl: DashletDef, group_object: str | None) -> dict[str, Any]:
    """``dl.config``, with a filter spec in ``filters`` compiled to the wire.

    Wire filters (a ``custom_filters`` block, as a live read returns) pass
    through untouched. ``group_object`` is a chart group's object, which the
    server gives a dashlet that leaves its own ``custom_object`` out, so a
    filter spec compiles against it then.
    """
    config = dl.config or {}
    filters = config.get("filters")
    if not is_filter_spec(filters):
        return config
    name = dl.name or _DEFAULT_DASHLET_NAME
    entity_type = config.get("entity_type")
    if entity_type != "custom_object":
        raise PlanError(
            f"dashlet '{name}': entity_type '{entity_type}' has no record "
            f"filter. A filter spec works on {FILTERABLE_TYPES_TEXT}."
        )
    object_id = dl.custom_object or group_object or config.get("object_id")
    if not object_id:
        raise PlanError(
            f"dashlet '{name}': a filter spec needs the dashlet's "
            "custom_object to resolve field names against"
        )
    try:
        return {**config, "filters": compile_filters(filters, object_id)}
    except ValueError as e:
        raise PlanError(f"dashlet '{name}': {e}") from e


def _dashlet_payload(
    dl: DashletDef, *, create: bool, group_object: str | None = None
) -> dict[str, Any]:
    """The dashlet body: only the fields the spec sets.

    An update is a PATCH, so a field left out keeps its live value. On create
    a missing ``name`` gets ``[default]`` and a missing ``layout`` or
    ``custom_object`` is left to the server. A create without ``config``
    never gets here: the plan refuses it (``_check_new_dashlets_have_config``).

    ``custom_object`` is the one field where an explicit ``null`` is a value:
    it's sent whenever the spec has the key, so an update can unlink a
    dashlet from its object. The server treats a null and a missing key alike
    on create (``DashletSerializer._validate_custom_object`` reads
    ``attrs.get("custom_object")``), so create follows the same rule.

    ``group_object`` is the chart group's object on a ``chart_group``, else
    ``None``. It's only the fallback a filter spec compiles against; it's
    never sent as the dashlet's ``custom_object``.
    """
    payload: dict[str, Any] = {}
    if dl.name is not None:
        payload["name"] = dl.name
    elif create:
        payload["name"] = _DEFAULT_DASHLET_NAME
    if "custom_object" in dl.model_fields_set:
        payload["custom_object"] = dl.custom_object
    if dl.layout is not None:
        payload["layout"] = dl.layout
    if dl.config is not None:
        payload["config"] = _dashlet_config(dl, group_object)
    return payload


def _dashlet_label(dl: DashletDef, index: int) -> str:
    """Human token for a dashlet op key: its name, else its report_type, else i."""
    if dl.name and dl.name != _DEFAULT_DASHLET_NAME:
        base = dl.name
    else:
        base = str((dl.config or {}).get("report_type") or f"dashlet{index}")
    return f"{index}:{base}"


def plan_create_dashboard(spec: dict[str, Any] | DashboardDef) -> Plan:
    """Plan the creation of one dashboard/homepage and its dashlets."""
    d = spec if isinstance(spec, DashboardDef) else DashboardDef.model_validate(spec)
    env = load_env_config().name

    dash_type = d.type or _DEFAULT_DASHBOARD_TYPE
    if dash_type == "chart_group" and not d.custom_object:
        raise PlanError("chart_group dashboards require a 'custom_object' UUID.")
    _check_no_custom_object_dashlets_on_generic(
        dash_type, d.dashlets, type_defaulted=d.type is None
    )
    _check_chart_group_dashlet_objects(dash_type, d.custom_object, d.dashlets)
    _check_new_dashlets_have_config(list(enumerate(d.dashlets)))
    group_object = d.custom_object if dash_type == "chart_group" else None

    existing = next(
        (x for x in list_dashboards() if x.get("api_name") == d.api_name), None
    )
    if existing is not None:
        raise PlanError(
            f"dashboard '{d.api_name}' already exists (uuid {existing['id']}). "
            "Use `dashboards update` instead."
        )

    ops: list[PlanOperation] = [
        PlanOperation(
            action="create",
            kind="dashboard",
            key=d.api_name,
            preview={
                "env": env,
                "api_name": d.api_name,
                "name": d.name,
                "type": dash_type,
                "dashlets": len(d.dashlets),
            },
            payload=_dashboard_payload(d),
        )
    ]
    for i, dl in enumerate(d.dashlets):
        ops.append(
            PlanOperation(
                action="create",
                kind="dashlet",
                key=f"{d.api_name}.{_dashlet_label(dl, i)}",
                preview={
                    "env": env,
                    "name": dl.name or _DEFAULT_DASHLET_NAME,
                    "report_type": (dl.config or {}).get("report_type"),
                    "chart_type": (dl.config or {}).get("chart_type"),
                },
                payload=_dashlet_payload(dl, create=True, group_object=group_object),
                deferred_parent_object_key=d.api_name,
            )
        )
    return Plan.build(
        env=env,
        summary=f"Create {dash_type} '{d.api_name}' with {len(d.dashlets)} dashlet(s)",
        operations=ops,
    )


def plan_update_dashboard(dashboard: str, spec: dict[str, Any] | DashboardDef) -> Plan:
    """Plan an update to an existing dashboard's metadata and/or dashlets.

    ``dashboard`` is the dashboard's UUID or api_name. Metadata fields that
    differ from live state produce a PATCH op. Dashlets are diffed by ``id``:
    a dashlet in the spec with an ``id`` that exists → update op; without an
    ``id`` → create op. Dashlets present live but absent from the spec are
    left untouched (removal is out of scope for this verb).
    """
    d = spec if isinstance(spec, DashboardDef) else DashboardDef.model_validate(spec)
    env = load_env_config().name

    try:
        live = get_dashboard_detail(dashboard)
    except LookupError as e:
        raise PlanError(str(e)) from e

    dash_id = live["id"]
    raw = live["raw"]
    # An update can't change a dashboard's type or custom_object (the server's
    # DashboardSerializer.update drops both), and dashlets are checked against
    # the persisted dashboard, so these checks use the live values only.
    live_type = raw.get("type")
    live_object = raw.get("custom_object")
    _check_no_custom_object_dashlets_on_generic(live_type, d.dashlets)
    _check_chart_group_dashlet_objects(live_type, live_object, d.dashlets)
    group_object = live_object if live_type == "chart_group" else None
    live_dashlet_ids = {dl.get("id") for dl in (raw.get("dashlets") or [])}
    _check_new_dashlets_have_config(
        [
            (i, dl)
            for i, dl in enumerate(d.dashlets)
            if not (dl.id and dl.id in live_dashlet_ids)
        ]
    )

    # --- dashboard metadata diff ---------------------------------------
    payload: dict[str, Any] = {}
    diff: dict[str, Any] = {}
    for key, new in (
        ("name", d.name),
        ("type", d.type),
        ("custom_object", d.custom_object),
        ("hidden", d.hidden),
        ("published", d.published),
    ):
        if new is not None and new != raw.get(key):
            payload[key] = new
            diff[key] = (raw.get(key), new)
    if d.style_settings is not None and d.style_settings != raw.get("style_settings"):
        payload["style_settings"] = d.style_settings
        diff["style_settings"] = ("…", "…(changed)")
    if d.sharing_settings is not None and d.sharing_settings != raw.get(
        "sharing_settings"
    ):
        payload["sharing_settings"] = normalize_sharing_settings(d.sharing_settings)
        diff["sharing_settings"] = ("…", "…(changed)")

    ops: list[PlanOperation] = [
        PlanOperation(
            action="update" if payload else "skip",  # type: ignore[arg-type]
            kind="dashboard",
            key=d.api_name or dash_id,
            preview={
                "env": env,
                "dashboard": d.api_name or dash_id,
                "diff": {k: f"{v[0]} → {v[1]}" for k, v in diff.items()}
                or "no metadata changes",
            },
            payload=payload,
            existing_uuid=dash_id,
        )
    ]

    # --- dashlet diff (create new / update by id) ----------------------
    for i, dl in enumerate(d.dashlets):
        if dl.id and dl.id in live_dashlet_ids:
            preview: dict[str, Any] = {"env": env}
            if dl.name is not None:
                preview["dashlet"] = dl.name
            preview["id"] = dl.id[:8]
            preview["report_type"] = (dl.config or {}).get("report_type")
            ops.append(
                PlanOperation(
                    action="update",
                    kind="dashlet",
                    key=f"{d.api_name or dash_id}.{_dashlet_label(dl, i)}",
                    preview=preview,
                    payload=_dashlet_payload(
                        dl, create=False, group_object=group_object
                    ),
                    existing_uuid=dl.id,
                    parent_object_uuid=dash_id,
                )
            )
        else:
            ops.append(
                PlanOperation(
                    action="create",
                    kind="dashlet",
                    key=f"{d.api_name or dash_id}.{_dashlet_label(dl, i)}",
                    preview={
                        "env": env,
                        "dashlet": dl.name or _DEFAULT_DASHLET_NAME,
                        "report_type": (dl.config or {}).get("report_type"),
                    },
                    payload=_dashlet_payload(
                        dl, create=True, group_object=group_object
                    ),
                    parent_object_uuid=dash_id,
                )
            )

    n_changes = sum(1 for op in ops if op.action != "skip")
    return Plan.build(
        env=env,
        summary=(
            f"Update dashboard '{d.api_name or dash_id}' ({n_changes} change(s))"
            if n_changes
            else f"No changes to dashboard '{d.api_name or dash_id}'"
        ),
        operations=ops,
    )


def plan_duplicate_dashboard(
    dashboard: str, *, name: str | None = None, api_name: str | None = None
) -> Plan:
    """Plan a copy of one dashboard that keeps the source's sharing.

    The server's copy has empty sharing (only its creator sees it) and is
    unpublished; the executor PATCHes the source's sharing, plus any ``name``
    and ``api_name``, onto it. ``published`` stays false.
    """
    env = load_env_config().name
    live = fetch_existing(
        "dashboard", dashboard, lambda: get_dashboard_detail(dashboard)
    )

    payload: dict[str, Any] = {
        "sharing_settings": normalize_sharing_settings(live["sharing_settings"])
    }
    if name:
        payload["name"] = name
    if api_name:
        payload["api_name"] = api_name

    op = PlanOperation(
        action="duplicate",
        kind="dashboard",
        key=f"dashboard:{live.get('api_name') or live['id']}:duplicate",
        preview={
            "env": env,
            "source": live.get("name"),
            "new_name": copy_name_preview(live.get("name"), name),
            "new_api_name": api_name
            or f"server default: '{live.get('api_name')}_copy_N'",
            "published": "false (a copy is always unpublished; publish with "
            "dashboards update)",
            "sharing": "copied from source",
        },
        payload=payload,
        existing_uuid=live["id"],
    )
    return Plan.build(
        env=env,
        summary=f"Duplicate dashboard '{live.get('name')}'",
        operations=[op],
    )
