"""`kizen business-apps link` / `unlink`: the `AppAssetRef` spec model, the
`plan_app_assets` planner (name resolution, matching, keys, warnings), partial
failure at apply, and the CLI's error paths. HTTP is mocked inline with respx;
name resolvers are monkeypatched where a route would only add noise.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from pydantic import ValidationError
from typer.testing import CliRunner

import kizen_builder.cli as cli
from kizen_builder.models.spec.business_apps import APP_ASSET_TYPES, AppAssetRef
from kizen_builder.tools import business_apps as ba_tools
from kizen_builder.tools.planners.app_assets import plan_app_assets
from kizen_builder.tools.plans import PlanError, apply_plan
from tests.conftest import FAKE_BASE_URL, FAKE_BUSINESS_ID

runner = CliRunner()

INSTALLS_URL = f"{FAKE_BASE_URL}/api/external-integrations/business-plugin-apps"
APPS_URL = (
    f"{FAKE_BASE_URL}/api/external-integrations/plugin-apps/{FAKE_BUSINESS_ID}/apps"
)
APP_ID = "00000000-0000-4000-8000-00000000a001"
MARKET_ID = "00000000-0000-4000-8000-00000000a002"
ASSETS_URL = f"{INSTALLS_URL}/{APP_ID}/assets"
APP = "sample_app_abc123"
MARKET = "market_plugin"

OBJ_ID = "00000000-0000-4000-8000-00000000c001"
ROLE_ID = "00000000-0000-4000-8000-00000000c002"
GROUP_ID = "00000000-0000-4000-8000-00000000c003"
FG_ID = "00000000-0000-4000-8000-00000000c004"
FG_ID_2 = "00000000-0000-4000-8000-00000000c005"
TT_ID = "00000000-0000-4000-8000-00000000c006"
ET_ID = "00000000-0000-4000-8000-00000000c007"

INSTALLS = [
    {
        "id": APP_ID,
        "source": "business",
        "plugin_app": {"api_name": APP, "name": "Sample App"},
    },
    {
        "id": MARKET_ID,
        "source": "marketplace",
        "plugin_app": {"api_name": MARKET, "name": "Market Plugin"},
    },
]
APPS = [
    {
        "api_name": APP,
        "base_api_name": "sample_app",
        "name": "Sample App",
        "status": "preview",
        "live_version": None,
        "has_releases": False,
    }
]


def _link(
    asset_type: str,
    asset_id: str,
    api_name: str | None = None,
    origin: str = "manual",
    name: str = "Thing",
) -> dict[str, Any]:
    return {
        "asset_type": asset_type,
        "id": asset_id,
        "api_name": api_name,
        "name": name,
        "context": {},
        "origin": origin,
    }


PROJECTS_LINK = _link("custom_object", OBJ_ID, "projects", name="Projects")


def _serve(router: respx.MockRouter, links: list[dict[str, Any]]) -> respx.Route:
    """Serve the installs, the apps list and the app's links; return the
    assets GET route."""
    router.get(INSTALLS_URL).respond(json=INSTALLS)
    router.get(APPS_URL).respond(json={"results": APPS, "next": None})
    return router.get(ASSETS_URL).respond(json={"assets": links})


def _plan(links: list[dict[str, Any]], refs: Any, action: str = "link"):
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, links)
        return plan_app_assets(APP, refs, action)  # type: ignore[arg-type]


def _lists(
    monkeypatch: pytest.MonkeyPatch, lists: dict[tuple[str, str], list[Any]]
) -> list[tuple[str, str]]:
    """Serve the resolver's lists from ``lists``, keyed (kind, scope); return
    the reads it made."""
    reads: list[tuple[str, str]] = []

    def fetch(_self: Any, kind: str, scope: str) -> list[Any]:
        reads.append((kind, scope))
        return lists[(kind, scope)]

    monkeypatch.setattr(ba_tools.AssetResolver, "_fetch", fetch)
    return reads


def _no_resolvers(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a name list was read")

    monkeypatch.setattr(ba_tools.AssetResolver, "_fetch", boom)


# --- spec model ------------------------------------------------------------


def test_spec_rejects_an_unknown_type():
    with pytest.raises(ValidationError):
        AppAssetRef.model_validate({"type": "widget", "asset": "x"})


def test_spec_rejects_an_unknown_key():
    with pytest.raises(ValidationError):
        AppAssetRef.model_validate({"type": "object", "asset": "projects", "extra": 1})


def test_filter_group_by_name_needs_object():
    with pytest.raises(ValidationError, match="needs `object`"):
        AppAssetRef.model_validate({"type": "filter-group", "asset": "Hot leads"})
    ok = AppAssetRef.model_validate(
        {"type": "filter-group", "asset": "Hot leads", "object": "projects"}
    )
    assert ok.object == "projects"


def test_filter_group_by_uuid_passes_with_or_without_object():
    assert AppAssetRef.model_validate({"type": "filter-group", "asset": FG_ID})
    assert AppAssetRef.model_validate(
        {"type": "filter-group", "asset": FG_ID, "object": "projects"}
    )


@pytest.mark.parametrize("cli_type", sorted(set(APP_ASSET_TYPES) - {"filter-group"}))
def test_other_types_reject_object(cli_type):
    with pytest.raises(ValidationError, match="only to a filter-group"):
        AppAssetRef.model_validate(
            {"type": cli_type, "asset": "x", "object": "projects"}
        )


def test_spec_literal_and_type_map_have_the_same_keys():
    assert set(APP_ASSET_TYPES) == set(ba_tools.ASSET_TYPES)
    assert len(APP_ASSET_TYPES) == len(ba_tools.ASSET_TYPES)


def test_planner_validates_before_any_request():
    with respx.mock(assert_all_mocked=True) as router:
        with pytest.raises(ValidationError):
            plan_app_assets(APP, [{"type": "widget", "asset": "x"}], "link")
        assert router.calls.call_count == 0


def test_planner_empty_spec_is_a_plan_error():
    with respx.mock(assert_all_mocked=True) as router:
        with pytest.raises(PlanError, match="no assets given"):
            plan_app_assets(APP, [], "link")
        assert router.calls.call_count == 0


# --- name resolution -------------------------------------------------------


@pytest.mark.parametrize(
    "cli_type, api_type, scope, resolved",
    [
        ("role", "role", "", ROLE_ID),
        ("permission-group", "permission_group", "", GROUP_ID),
        ("filter-group", "filter_group", "projects", FG_ID),
        ("toolbar-template", "toolbar_template", "", TT_ID),
        ("email-template", "email_template", "", ET_ID),
    ],
)
def test_name_only_types_resolve_a_name_to_its_uuid(
    monkeypatch, cli_type, api_type, scope, resolved
):
    reads = _lists(
        monkeypatch,
        {
            (cli_type, scope): [
                {"id": "other", "name": "Other"},
                {"id": resolved, "name": "Named"},
            ]
        },
    )
    ref: dict[str, Any] = {"type": cli_type, "asset": "Named"}
    if cli_type == "filter-group":
        ref["object"] = "projects"
    plan = _plan([], [ref])

    (op,) = plan.operations
    assert op.action == "create"
    assert op.payload == {"asset_type": api_type, "asset": resolved}
    assert reads == [(cli_type, scope)]
    if cli_type == "filter-group":
        assert op.key == "filter-group:projects/Named"
    else:
        assert op.key == f"{cli_type}:Named"


def test_each_name_list_is_read_once_per_plan(monkeypatch):
    roles = [{"id": ROLE_ID, "name": "Ops"}, {"id": GROUP_ID, "name": "Sales"}]
    reads = _lists(
        monkeypatch,
        {
            ("role", ""): roles,
            ("filter-group", "projects"): [{"id": FG_ID, "name": "Hot"}],
            ("filter-group", "owners"): [{"id": FG_ID_2, "name": "Hot"}],
        },
    )
    refs = [
        {"type": "role", "asset": "Ops"},
        {"type": "role", "asset": "Sales"},
        {"type": "filter-group", "asset": "Hot", "object": "projects"},
        {"type": "filter-group", "asset": "Hot", "object": "owners"},
    ]
    plan = _plan([], refs)
    assert [op.payload["asset"] for op in plan.operations] == [
        ROLE_ID,
        GROUP_ID,
        FG_ID,
        FG_ID_2,
    ]
    assert reads == [
        ("role", ""),
        ("filter-group", "projects"),
        ("filter-group", "owners"),
    ]


@pytest.mark.parametrize(
    "cli_type, api_type",
    [
        ("role", "role"),
        ("permission-group", "permission_group"),
        ("filter-group", "filter_group"),
        ("toolbar-template", "toolbar_template"),
        ("email-template", "email_template"),
    ],
)
def test_a_uuid_skips_the_resolver(monkeypatch, cli_type, api_type):
    _no_resolvers(monkeypatch)
    plan = _plan([], [{"type": cli_type, "asset": ROLE_ID.upper()}])
    (op,) = plan.operations
    assert op.payload == {"asset_type": api_type, "asset": ROLE_ID}
    assert op.key == f"{cli_type}:{ROLE_ID}"


def test_an_api_name_type_is_sent_unchanged_without_a_resolver(monkeypatch):
    _no_resolvers(monkeypatch)
    plan = _plan([], [{"type": "object", "asset": "Projects"}])
    (op,) = plan.operations
    assert op.payload == {"asset_type": "custom_object", "asset": "Projects"}
    assert op.key == "object:projects"


def test_an_ambiguous_name_is_a_plan_error_listing_the_candidates():
    roles = {
        "results": [
            {"id": "role-id-a", "name": "Ops"},
            {"id": "role-id-b", "name": "Ops"},
        ],
        "next": None,
    }
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, [])
        router.get(f"{FAKE_BASE_URL}/api/role").respond(json=roles)
        with pytest.raises(PlanError) as exc:
            plan_app_assets(APP, [{"type": "role", "asset": "Ops"}], "link")
    msg = str(exc.value)
    assert "ambiguous" in msg and "2 matches" in msg
    assert "Ops (role-id-a)" in msg and "Ops (role-id-b)" in msg


def test_an_unknown_name_is_a_plan_error(monkeypatch):
    _lists(monkeypatch, {("toolbar-template", ""): [{"id": TT_ID, "name": "Main"}]})
    with pytest.raises(PlanError, match="no toolbar template 'Nope'; available: Main"):
        _plan([], [{"type": "toolbar-template", "asset": "Nope"}])


def test_an_ambiguous_email_template_name_is_a_plan_error(monkeypatch):
    templates = [{"id": ET_ID, "name": "Hi"}, {"id": TT_ID, "name": "hi"}]
    _lists(monkeypatch, {("email-template", ""): templates})
    with pytest.raises(PlanError, match=f"2 templates named 'Hi': {ET_ID}, {TT_ID}"):
        _plan([], [{"type": "email-template", "asset": "Hi"}])


# --- planner ---------------------------------------------------------------


@pytest.mark.parametrize(
    "asset",
    [
        OBJ_ID,
        OBJ_ID.upper(),
        OBJ_ID.replace("-", ""),
        "projects",
        "PROJECTS",
        "Projects",
    ],
    ids=["uuid-lower", "uuid-upper", "uuid-unhyphenated", "api", "API", "Api"],
)
def test_link_skips_an_asset_already_linked(asset):
    plan = _plan([PROJECTS_LINK], [{"type": "object", "asset": asset}])
    (op,) = plan.operations
    assert op.action == "skip"
    assert op.preview == {"app": APP, "status": "already linked (origin manual)"}


def test_link_does_not_match_another_type_with_the_same_id():
    link = _link("dashboard", OBJ_ID, "projects")
    plan = _plan([link], [{"type": "object", "asset": OBJ_ID}])
    assert plan.operations[0].action == "create"


def test_link_skip_keeps_an_automatic_link_and_names_its_origin():
    link = _link("custom_object", OBJ_ID, "projects", origin="automatic")
    plan = _plan([link], [{"type": "object", "asset": "projects"}])
    (op,) = plan.operations
    assert op.action == "skip"
    assert op.preview["status"] == "already linked (origin automatic)"


def test_unlink_skips_an_asset_that_is_not_linked():
    plan = _plan([], [{"type": "object", "asset": "projects"}], "unlink")
    (op,) = plan.operations
    assert op.action == "skip"
    assert op.preview == {"app": APP, "status": "not linked"}


def test_link_plans_a_create():
    plan = _plan([], [{"type": "automation", "asset": "Lead_Router"}])
    (op,) = plan.operations
    assert op.action == "create"
    assert op.kind == "app_asset"
    assert op.key == "automation:lead_router"
    assert op.existing_uuid == APP_ID
    assert op.payload == {"asset_type": "agentic_workflow", "asset": "Lead_Router"}
    assert op.preview == {"app": APP}
    assert plan.summary == f"Link 1 asset(s) to business app '{APP}'"


def test_unlink_plans_a_delete():
    link = {**PROJECTS_LINK, "id": OBJ_ID.upper().replace("-", "")}
    plan = _plan([link], [{"type": "object", "asset": "projects"}], "unlink")
    (op,) = plan.operations
    assert op.action == "delete"
    assert op.key == "object:projects"
    assert op.existing_uuid == APP_ID
    assert op.payload == {"asset_type": "custom_object", "asset": OBJ_ID}
    assert plan.summary == f"Unlink 1 asset(s) from business app '{APP}'"


@pytest.mark.parametrize("asset_id", [None, "not-a-uuid"], ids=["missing", "malformed"])
def test_invalid_id_on_api_name_match_errors_for_unlink_but_link_skips(asset_id):
    link = PROJECTS_LINK.copy()
    if asset_id is None:
        del link["id"]
    else:
        link["id"] = asset_id
    refs = [{"type": "object", "asset": "projects"}]

    with pytest.raises(PlanError, match="object:projects"):
        _plan([link], refs, "unlink")

    (op,) = _plan([link], refs, "link").operations
    assert op.action == "skip"


def test_unlink_a_linked_filter_group_by_name_is_a_delete(monkeypatch):
    _lists(
        monkeypatch,
        {("filter-group", "projects"): [{"id": FG_ID, "name": "Hot leads"}]},
    )
    link = _link("filter_group", FG_ID, None, name="Hot leads")
    plan = _plan(
        [link],
        [{"type": "filter-group", "asset": "Hot leads", "object": "projects"}],
        "unlink",
    )
    (op,) = plan.operations
    assert op.action == "delete"
    assert op.key == "filter-group:projects/Hot leads"
    assert op.payload == {"asset_type": "filter_group", "asset": FG_ID}


def test_filter_groups_with_one_name_on_two_objects_get_two_keys(monkeypatch):
    _lists(
        monkeypatch,
        {
            ("filter-group", "projects"): [{"id": FG_ID, "name": "Hot"}],
            ("filter-group", "owners"): [{"id": FG_ID_2, "name": "Hot"}],
        },
    )
    refs = [
        {"type": "filter-group", "asset": "Hot", "object": "projects"},
        {"type": "filter-group", "asset": "Hot", "object": "owners"},
        {"type": "filter-group", "asset": "Hot", "object": "projects"},
    ]
    plan = _plan([], refs)
    assert [op.key for op in plan.operations] == [
        "filter-group:projects/Hot",
        "filter-group:owners/Hot",
    ]
    assert [op.payload["asset"] for op in plan.operations] == [FG_ID, FG_ID_2]


def test_duplicated_refs_give_one_op():
    refs = [
        {"type": "object", "asset": "projects"},
        {"type": "object", "asset": "PROJECTS"},
        {"type": "role", "asset": ROLE_ID},
        {"type": "role", "asset": ROLE_ID.upper()},
    ]
    plan = _plan([], refs)
    assert [op.key for op in plan.operations] == ["object:projects", f"role:{ROLE_ID}"]


@pytest.mark.parametrize(
    "cli_type, api_type, origin, warning",
    [
        (
            "object",
            "custom_object",
            "automatic",
            "the app uses this asset; Kizen re-creates the link as automatic",
        ),
        (
            "role",
            "role",
            "automatic",
            "the app uses this asset; Kizen re-creates the link as automatic",
        ),
        (
            "object",
            "custom_object",
            "manual",
            "if the app still uses this asset, Kizen re-creates the link as automatic",
        ),
        (
            "chart-group",
            "chart_group",
            "import",
            "if the app still uses this asset, Kizen re-creates the link as automatic",
        ),
        ("role", "role", "manual", None),
        ("form", "form", "import", None),
    ],
)
def test_unlink_warnings(cli_type, api_type, origin, warning):
    link = _link(api_type, OBJ_ID, None, origin=origin)
    plan = _plan([link], [{"type": cli_type, "asset": OBJ_ID}], "unlink")
    (op,) = plan.operations
    assert op.action == "delete"
    assert op.preview.get("warning") == warning
    assert all(isinstance(v, str) for v in op.preview.values())


def test_a_three_asset_spec_is_one_plan_with_three_ops(monkeypatch):
    _no_resolvers(monkeypatch)
    refs = [
        {"type": "object", "asset": "projects"},
        {"type": "secret", "asset": "api_key"},
        {"type": "role", "asset": ROLE_ID},
    ]
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, [PROJECTS_LINK])
        plan = plan_app_assets(APP, refs, "link")
        methods = {c.request.method for c in router.calls}
    assert [op.action for op in plan.operations] == ["skip", "create", "create"]
    assert {op.existing_uuid for op in plan.operations} == {APP_ID}
    assert plan.summary == f"Link 3 asset(s) to business app '{APP}'"
    assert plan.business_id == FAKE_BUSINESS_ID
    assert methods == {"GET"}


def test_the_app_resolves_by_base_api_name_and_install_uuid():
    for ref in ("sample_app", APP_ID):
        with respx.mock(assert_all_mocked=True) as router:
            _serve(router, [])
            plan = plan_app_assets(
                ref, [{"type": "object", "asset": "projects"}], "link"
            )
        assert plan.operations[0].existing_uuid == APP_ID


def test_a_marketplace_install_is_a_plan_error():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _serve(router, [])
        assets = router.get(f"{INSTALLS_URL}/{MARKET_ID}/assets")
        with pytest.raises(PlanError, match="marketplace install"):
            plan_app_assets(MARKET, [{"type": "object", "asset": "projects"}], "link")
        assert not assets.called


def test_a_404_from_the_asset_route_names_the_app_with_the_detail():
    detail = "No BusinessPluginApp matches the given query."
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, []).mock(
            return_value=httpx.Response(404, json={"detail": detail})
        )
        with pytest.raises(PlanError) as exc:
            plan_app_assets(APP, [{"type": "object", "asset": "projects"}], "unlink")
    assert str(exc.value) == f"business app '{APP}' not found: {detail}"


# --- partial failure -------------------------------------------------------


def test_a_failed_link_does_not_stop_the_next_and_a_replan_skips_it():
    refs = [
        {"type": "object", "asset": "missing_obj"},
        {"type": "object", "asset": "projects"},
    ]
    plan = _plan([], refs)
    with respx.mock(assert_all_mocked=True) as router:
        post = router.post(ASSETS_URL).mock(
            side_effect=[
                httpx.Response(
                    400, json={"asset": "Custom Object 'missing_obj' not found."}
                ),
                httpx.Response(201, json={**PROJECTS_LINK, "origin": "manual"}),
            ]
        )
        result = apply_plan(plan)
    assert post.call_count == 2
    assert [json.loads(c.request.content) for c in post.calls] == [
        {"asset_type": "custom_object", "asset": "missing_obj"},
        {"asset_type": "custom_object", "asset": "projects"},
    ]
    assert [r.status for r in result.results] == ["failed", "ok"]
    assert not result.all_ok

    replan = _plan([PROJECTS_LINK], refs)
    assert [op.action for op in replan.operations] == ["create", "skip"]


def test_partial_failure_through_the_cli_shows_both_rows_and_exits_1(tmp_path):
    spec = tmp_path / "assets.json"
    spec.write_text(
        json.dumps(
            [
                {"type": "object", "asset": "missing_obj"},
                {"type": "object", "asset": "projects"},
            ]
        )
    )
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, [])
        router.post(ASSETS_URL).mock(
            side_effect=[
                httpx.Response(
                    400, json={"asset": "Custom Object 'missing_obj' not found."}
                ),
                httpx.Response(201, json=PROJECTS_LINK),
            ]
        )
        result = runner.invoke(
            cli.app,
            ["business-apps", "link", APP, "--spec-file", str(spec), "--yes", "--json"],
        )
    assert result.exit_code == 1, result.output
    rows = json.loads(result.stdout)["results"]
    assert [(r["key"], r["status"]) for r in rows] == [
        ("object:missing_obj", "failed"),
        ("object:projects", "ok"),
    ]


# --- CLI -------------------------------------------------------------------


def _invoke(*args: str):
    return runner.invoke(cli.app, ["business-apps", *args])


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_cli_link_single_asset_dry_run_sends_only_gets():
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, [])
        result = _invoke("link", APP, "object", "projects", "--dry-run", "--json")
        methods = {c.request.method for c in router.calls}
    assert result.exit_code == 0, result.output
    plan = json.loads(result.stdout)
    (op,) = plan["operations"]
    assert (op["action"], op["kind"], op["key"]) == (
        "create",
        "app_asset",
        "object:projects",
    )
    assert methods == {"GET"}


def test_cli_link_applies_a_post_and_unlink_a_delete_with_the_body():
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, [])
        post = router.post(ASSETS_URL).respond(201, json=PROJECTS_LINK)
        result = _invoke("link", APP, "object", "projects", "--yes")
    assert result.exit_code == 0, result.output
    assert json.loads(post.calls.last.request.content) == {
        "asset_type": "custom_object",
        "asset": "projects",
    }

    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, [PROJECTS_LINK])
        delete = router.delete(ASSETS_URL).respond(204)
        result = _invoke("unlink", APP, "object", "projects", "--yes")
    assert result.exit_code == 0, result.output
    assert json.loads(delete.calls.last.request.content) == {
        "asset_type": "custom_object",
        "asset": OBJ_ID,
    }


def test_cli_link_on_a_marketplace_install_is_a_plan_error():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _serve(router, [])
        result = _invoke("link", MARKET, "object", "projects", "--yes")
    assert result.exit_code == 1, result.output
    assert "plan error:" in result.stderr
    assert "marketplace install" in _flat(result.stderr)


def test_cli_link_unknown_app_is_a_local_did_you_mean():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _serve(router, [])
        result = _invoke("link", "sample_ap", "object", "projects", "--yes")
        asset_calls = [c for c in router.calls if "/assets" in c.request.url.path]
    assert result.exit_code == 1, result.output
    err = _flat(result.stderr)
    assert "plan error:" in err
    assert "no business app 'sample_ap'" in err and "did you mean" in err
    assert asset_calls == []


@pytest.mark.parametrize(
    "spec",
    [
        [{"type": "widget", "asset": "x"}],
        [{"type": "object", "asset": "projects", "object": "projects"}],
        [{"type": "filter-group", "asset": "Hot"}],
        {"type": "object", "asset": "projects"},
    ],
    ids=["unknown-type", "object-on-object", "filter-group-no-object", "not-a-list"],
)
def test_cli_bad_spec_is_a_spec_error(tmp_path, spec):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    with respx.mock(assert_all_mocked=True) as router:
        result = _invoke("link", APP, "--spec-file", str(path), "--yes")
        assert router.calls.call_count == 0
    assert result.exit_code == 1, result.output
    assert "spec error:" in result.stderr
    assert "plan error:" not in result.stderr
    assert "internal:" not in result.stderr


def test_cli_unknown_single_asset_type_is_a_usage_error():
    with respx.mock(assert_all_mocked=True) as router:
        result = _invoke("link", APP, "widget", "x", "--yes")
        assert router.calls.call_count == 0
    assert result.exit_code == 2, result.output
    text = " ".join(result.output.split())
    assert "unknown asset type 'widget'. Types: object," in text


def test_cli_empty_spec_is_a_plan_error(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text("[]")
    with respx.mock(assert_all_mocked=True):
        result = _invoke("unlink", APP, "--spec-file", str(path), "--yes")
    assert result.exit_code == 1, result.output
    assert "plan error:" in result.stderr
    assert "no assets given" in result.stderr


def test_cli_type_without_asset_is_a_usage_error():
    with respx.mock(assert_all_mocked=True) as router:
        result = _invoke("link", APP, "object", "--yes")
        assert router.calls.call_count == 0
    assert result.exit_code == 2, result.output


def test_cli_type_with_spec_file_is_a_usage_error(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps([{"type": "object", "asset": "projects"}]))
    with respx.mock(assert_all_mocked=True) as router:
        result = _invoke("unlink", APP, "object", "projects", "--spec-file", str(path))
        assert router.calls.call_count == 0
    assert result.exit_code == 2, result.output


def test_cli_object_without_type_is_a_usage_error(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps([{"type": "object", "asset": "projects"}]))
    result = _invoke("link", APP, "--spec-file", str(path), "--object", "projects")
    assert result.exit_code == 2, result.output


def test_cli_asset_route_404_after_resolution_names_the_app_with_the_detail():
    detail = "No BusinessPluginApp matches the given query."
    with respx.mock(assert_all_mocked=True) as router:
        _serve(router, []).mock(
            return_value=httpx.Response(404, json={"detail": detail})
        )
        result = _invoke("link", APP, "object", "projects", "--yes")
    assert result.exit_code == 1, result.output
    err = _flat(result.stderr)
    assert "plan error:" in err
    assert f"business app '{APP}' not found: {detail}" in err
