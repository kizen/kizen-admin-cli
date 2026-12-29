"""Live round-trip for business-app asset links.

Links three throwaway assets of different types (a custom object, a toolbar
template and a filter group) to a business app in one plan, checks that the
app's links show them as ``manual``, then unlinks them and checks they're gone.

The app comes from ``$KIZEN_DRIFT_BUSINESS_APP``, an api_name. Use a business
app created fresh and never published: linking writes to the app, so the
module checks that the app is preview-only before it writes anything. That
check can't detect a release that was later deleted.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from kizen_builder.api import plugins as plugins_api
from kizen_builder.api import saved_views as sv_api
from kizen_builder.api import toolbar_templates as tt_api
from kizen_builder.api.saved_views import FILTER_GROUPS_BASE
from kizen_builder.tools import business_apps as ba_tools
from kizen_builder.tools.planners.app_assets import plan_app_assets
from kizen_builder.tools.planners.saved_views import plan_create_filter_group
from kizen_builder.tools.planners.toolbar_templates import (
    plan_create_toolbar_template,
)
from kizen_builder.tools.plans import apply_plan
from tests.drift.conftest import debris_name

pytestmark = pytest.mark.drift

APP_ENV_VAR = "KIZEN_DRIFT_BUSINESS_APP"


@pytest.fixture(scope="module")
def preview_only_app(drift_client, drift_config) -> dict[str, Any]:
    """The business app named by ``$KIZEN_DRIFT_BUSINESS_APP``, checked to be
    preview-only before this module writes anything."""
    ref = os.environ.get(APP_ENV_VAR)
    if not ref:
        pytest.skip(
            f"{APP_ENV_VAR} is unset. It takes the api_name of a preview-only "
            "business app on the drift business: one created fresh and never "
            "published."
        )
    try:
        app = ba_tools.resolve_business_app(drift_client, drift_config.business_id, ref)
    except LookupError as e:
        pytest.fail(f"{APP_ENV_VAR}={ref!r} does not resolve: {e}")
    row = next(
        (
            a
            for a in plugins_api.list_business_apps(
                drift_client, drift_config.business_id
            )
            if a.get("api_name") == app["api_name"]
        ),
        None,
    )
    assert row is not None, (
        f"{APP_ENV_VAR}={ref!r}: no apps-list row for '{app['api_name']}', so "
        "its release state can't be checked. Refusing to write."
    )
    problems = []
    if row.get("status") != "preview":
        problems.append(f"status is {row.get('status')!r}, not 'preview'")
    if row.get("live_version") is not None:
        problems.append(f"live_version is {row.get('live_version')!r}, not null")
    if row.get("has_releases") is not False:
        problems.append(f"has_releases is {row.get('has_releases')!r}, not false")
    assert not problems, (
        f"{APP_ENV_VAR}={ref!r} is not a preview-only business app: "
        + "; ".join(problems)
        + ". Refusing to write; use an app created fresh and never published."
    )
    return app


def _links(drift_client, app_id: str) -> list[dict[str, Any]]:
    return ba_tools.read_app_links(drift_client, app_id)


def _find(
    links: list[dict[str, Any]], api_type: str, asset_id: str
) -> dict[str, Any] | None:
    expected_id = uuid.UUID(asset_id)
    for link in links:
        if link.get("asset_type") != api_type:
            continue
        try:
            link_id = uuid.UUID(str(link.get("id")))
        except ValueError:
            continue
        if link_id == expected_id:
            return link
    return None


def _unlinker(
    drift_client, app_id: str, api_type: str, asset: str, present: Callable[[], bool]
) -> Callable[[], None]:
    """Unlink one asset, through the API wrapper so a failure raises. A link
    that's already gone (the test unlinked it) is a no-op."""

    def unlink() -> None:
        if present():
            plugins_api.remove_app_asset(
                drift_client, app_id, {"asset_type": api_type, "asset": asset}
            )

    return unlink


def test_link_and_unlink_three_asset_types(
    request, drift_client, drift_config, scratch, preview_only_app
):
    app_id = preview_only_app["id"]
    # Only after the preview-only check: drift_object may be created here.
    drift_object = request.getfixturevalue("drift_object")

    # A toolbar template, registered for cleanup by the id apply returns.
    tt_name = debris_name("app asset toolbar")
    tt_result = apply_plan(
        plan_create_toolbar_template({"name": tt_name, "entries": []})
    )
    (tt_op,) = tt_result.results
    if tt_op.server_uuid:
        tt_id = tt_op.server_uuid
        scratch.track(
            "toolbar template",
            tt_id,
            lambda: tt_api.delete_toolbar_template(drift_client, tt_id),
        )
    assert tt_result.all_ok and tt_op.server_uuid, tt_op.message

    # A filter group on drift_object, the same way.
    fg_name = debris_name("app asset filter group")
    fg_result = apply_plan(
        plan_create_filter_group(
            drift_object["api_name"],
            # Kizen refuses a filter group without a config.
            {
                "name": fg_name,
                "config": {"all": [{"field": "name", "op": "contains", "value": "x"}]},
            },
        )
    )
    (fg_op,) = fg_result.results
    if fg_op.server_uuid:
        fg_id = fg_op.server_uuid
        scratch.track(
            "filter group",
            fg_id,
            lambda: sv_api.delete_saved_view(
                drift_client, drift_object["uuid"], FILTER_GROUPS_BASE, fg_id
            ),
        )
    assert fg_result.all_ok and fg_op.server_uuid, fg_op.message

    obj_api_name = drift_object["api_name"]
    obj_id = str(uuid.UUID(drift_object["uuid"]))
    wanted = [
        ("custom_object", obj_id),
        ("toolbar_template", tt_id),
        ("filter_group", fg_id),
    ]

    # Link cleanups go in before the links, so the ledger (reverse order)
    # unlinks before it deletes the assets.
    for api_type, asset in wanted:
        scratch.track(
            "business app link",
            f"{api_type}:{asset}",
            _unlinker(
                drift_client,
                app_id,
                api_type,
                asset,
                lambda t=api_type, a=asset: (
                    _find(_links(drift_client, app_id), t, a) is not None
                ),
            ),
        )

    refs = [
        {"type": "object", "asset": obj_api_name},
        {"type": "toolbar-template", "asset": tt_id},
        {"type": "filter-group", "asset": fg_id},
    ]
    link_plan = plan_app_assets(preview_only_app["api_name"], refs, "link")
    assert [op.action for op in link_plan.operations] == ["create"] * 3
    linked = apply_plan(link_plan)
    assert linked.all_ok, [r.message for r in linked.results]

    after_link = _links(drift_client, app_id)
    for api_type, asset in wanted:
        link = _find(after_link, api_type, asset)
        assert link is not None, f"{api_type} {asset} is not linked: {after_link}"
        assert link.get("origin") == "manual", link
        if api_type == "custom_object":
            assert link.get("api_name") == obj_api_name, link

    unlink_plan = plan_app_assets(preview_only_app["api_name"], refs, "unlink")
    assert [op.action for op in unlink_plan.operations] == ["delete"] * 3
    object_key = f"object:{obj_api_name.lower()}"
    object_op = next(op for op in unlink_plan.operations if op.key == object_key)
    assert object_op.payload == {"asset_type": "custom_object", "asset": obj_id}
    unlinked = apply_plan(unlink_plan)
    assert unlinked.all_ok, [r.message for r in unlinked.results]

    after_unlink = _links(drift_client, app_id)
    for api_type, asset in wanted:
        assert _find(after_unlink, api_type, asset) is None, (
            f"{api_type} {asset} is still linked after unlink: {after_unlink}"
        )
