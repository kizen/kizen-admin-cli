"""Plan linking assets to, or unlinking them from, a business app.

Every asset becomes one ``app_asset`` op in a single plan, so a batch has one
approval. ``existing_uuid`` is the app's install id. An asset that is already
linked (link) or isn't linked (unlink) is a skip; skipping a link also keeps
an ``automatic`` or ``import`` link from turning ``manual``.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import TypeAdapter

from kizen_builder.api.client import KizenAPIError, KizenClient
from kizen_builder.config import load_env_config
from kizen_builder.models.spec.business_apps import AppAssetRef
from kizen_builder.tools import business_apps as ba_tools
from kizen_builder.tools.plans import Action, Plan, PlanError, PlanOperation
from kizen_builder.utils import is_uuid

_SPEC = TypeAdapter(list[AppAssetRef])

# Asset types Kizen links automatically when the app uses them, so an unlink
# comes back as `automatic` while the app still does.
_AUTO_LINKED = frozenset(
    {"object", "automation", "secret", "dashboard", "homepage", "chart-group"}
)


def _key(ref: AppAssetRef) -> str:
    if is_uuid(ref.asset):
        return f"{ref.type}:{uuid.UUID(ref.asset)}"
    if ref.type == "filter-group":
        return f"{ref.type}:{ref.object}/{ref.asset}"
    if ref.type in ba_tools.NAME_ONLY_TYPES:
        return f"{ref.type}:{ref.asset}"
    return f"{ref.type}:{ref.asset.lower()}"


def _matches(
    link: dict[str, Any], api_type: str, value: str, asset_id: str | None
) -> bool:
    if link.get("asset_type") != api_type:
        return False
    if asset_id is not None:
        try:
            return uuid.UUID(str(link.get("id"))) == uuid.UUID(asset_id)
        except ValueError:
            return False
    api_name = link.get("api_name")
    return bool(api_name) and str(api_name).lower() == value.lower()


def _unlink_warning(cli_type: str, origin: str | None) -> str | None:
    if origin == "automatic":
        return "the app uses this asset; Kizen re-creates the link as automatic"
    if cli_type in _AUTO_LINKED:
        return (
            "if the app still uses this asset, Kizen re-creates the link as automatic"
        )
    return None


def _ops(
    resolver: ba_tools.AssetResolver,
    app: dict[str, Any],
    links: list[dict[str, Any]],
    specs: list[AppAssetRef],
    action: Literal["link", "unlink"],
) -> list[PlanOperation]:
    ops: list[PlanOperation] = []
    seen: set[str] = set()
    for ref in specs:
        key = _key(ref)
        if key in seen:
            continue
        seen.add(key)
        try:
            value, asset_id = resolver.resolve(ref.type, ref.asset, ref.object)
        except (LookupError, ValueError) as e:
            raise PlanError(str(e)) from e
        api_type = ba_tools.ASSET_TYPES[ref.type]
        link = next(
            (li for li in links if _matches(li, api_type, value, asset_id)), None
        )
        preview: dict[str, Any] = {"app": app["api_name"]}
        op_action: Action
        if action == "link":
            if link is not None:
                op_action = "skip"
                preview["status"] = f"already linked (origin {link.get('origin')})"
            else:
                op_action = "create"
        elif link is None:
            op_action = "skip"
            preview["status"] = "not linked"
        else:
            op_action = "delete"
            try:
                value = str(uuid.UUID(str(link.get("id"))))
            except ValueError as e:
                raise PlanError(f"linked asset '{key}' has no valid UUID") from e
            warning = _unlink_warning(ref.type, link.get("origin"))
            if warning:
                preview["warning"] = warning
        ops.append(
            PlanOperation(
                action=op_action,
                kind="app_asset",
                key=key,
                preview=preview,
                payload={"asset_type": api_type, "asset": value},
                existing_uuid=app["id"],
            )
        )

    return ops


def plan_app_assets(app_ref: str, refs: Any, action: Literal["link", "unlink"]) -> Plan:
    """Plan linking (``action="link"``) or unlinking ``refs`` on one app.

    ``refs`` is a list of ``{type, asset, object?}``. A malformed list raises
    pydantic's ``ValidationError``. An unresolved app or name, or a matched
    unlink asset without a valid UUID, raises ``PlanError``.
    """
    specs = _SPEC.validate_python(refs)
    if not specs:
        raise PlanError("no assets given")

    config = load_env_config()
    with KizenClient(config) as client:
        try:
            app = ba_tools.resolve_business_app(client, config.business_id, app_ref)
        except LookupError as e:
            raise PlanError(str(e)) from e
        try:
            links = ba_tools.read_app_links(client, app["id"])
        except KizenAPIError as e:
            if e.status_code != 404:
                raise
            raise PlanError(
                f"business app '{app_ref}' not found: {ba_tools.not_found_detail(e)}"
            ) from e
        ops = _ops(ba_tools.AssetResolver(client), app, links, specs, action)

    verb = "Link" if action == "link" else "Unlink"
    prep = "to" if action == "link" else "from"
    return Plan.build(
        env=config.name,
        summary=f"{verb} {len(ops)} asset(s) {prep} business app '{app['api_name']}'",
        operations=ops,
        business_id=config.business_id,
    )
