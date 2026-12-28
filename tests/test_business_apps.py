"""`kizen business-apps` and the plan-time checks on plugin_code_step, against
`tests/fixtures/business_apps/` (bootstrap shape confirmed live 2026-12-03)."""

from __future__ import annotations

import json

import pytest
import respx
from rich.text import Text
from typer.testing import CliRunner

import kizen_builder.cli as cli
from kizen_builder.api import plugins as plugins_api
from kizen_builder.api.client import KizenClient
from kizen_builder.config import load_env_config
from kizen_builder.models.spec import AutomationDef
from kizen_builder.tools import business_apps as ba_tools
from kizen_builder.tools.planners import automations as ma
from kizen_builder.tools.planners.automations import (
    LiveContext,
    _build_automation_payload,
    plan_create_automation,
    plugin_binding_warnings,
)
from kizen_builder.tools.plans import PlanError
from tests.conftest import FAKE_BASE_URL, FAKE_BUSINESS_ID, load_fixture, request_json

runner = CliRunner()
BOOTSTRAP_URL = f"{FAKE_BASE_URL}/api/external-integrations/bootstrap"
APPS_URL = (
    f"{FAKE_BASE_URL}/api/external-integrations/plugin-apps/{FAKE_BUSINESS_ID}/apps"
)


@pytest.fixture
def served() -> respx.MockRouter:
    with respx.mock as router:
        router.get(BOOTSTRAP_URL).respond(
            json=load_fixture("business_apps/bootstrap.json")
        )
        router.get(APPS_URL).respond(json=load_fixture("business_apps/apps.json"))
        yield router


def _invoke(*args: str):
    return runner.invoke(cli.app, ["business-apps", *args])


# --- list ------------------------------------------------------------------


def test_list_names_each_install_with_its_kind_version_and_step_count(served):
    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    rows = {r["api_name"]: r for r in json.loads(result.stdout)}
    assert {k: (r["kind"], r["steps"]) for k, r in rows.items()} == {
        "draft_app_a1b2c3": ("business app", 0),
        "example_plugin": ("plugin", 3),
        "example_plugin_preview_some_branch": ("plugin preview", 1),
        "field_tools_a1b2c3": ("business app", 0),
        "kizen_ai": ("plugin", 0),
    }
    assert rows["field_tools_a1b2c3"]["base_api_name"] == "field_tools"
    assert rows["field_tools_a1b2c3"]["version"] == "2"
    # Bootstrap shows the viewer's own preview of an unpublished app.
    assert rows["draft_app_a1b2c3"]["version"] == "preview"
    assert "base_api_name" not in rows["example_plugin"]


def test_list_with_steps_keeps_only_installs_that_ship_one(served):
    result = _invoke("list", "--with-steps", "-o", "csv")
    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "api_name,name,kind,version,steps,base_api_name,status"
    assert [line.split(",")[0] for line in lines[1:]] == [
        "example_plugin",
        "example_plugin_preview_some_branch",
    ]


def test_list_table_renders(served):
    result = _invoke("list")
    assert result.exit_code == 0, result.output
    assert "Example Plugin" in result.stdout
    assert "plugin preview" in result.stdout


# --- steps -----------------------------------------------------------------


def test_steps_lists_each_step_with_its_inputs_and_outputs(served):
    result = _invoke("steps", "example_plugin", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["api_name"] == "example_plugin"
    post = next(s for s in data["steps"] if s["action_step_api_name"] == "post_note")
    assert [(p["name"], p.get("required")) for p in post["inputs"]] == [
        ("note", True),
        ("tone", False),
    ]
    assert "script" not in result.stdout


def test_steps_table_marks_required_names(served):
    result = _invoke("steps", "example_plugin")
    assert result.exit_code == 0, result.output
    assert "note*, tone" in result.stdout
    # A plugin read doesn't need the business-app list.
    assert not served.routes[1].called


def test_steps_resolves_a_business_app_base_api_name(served):
    result = _invoke("steps", "field_tools", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["api_name"] == "field_tools_a1b2c3"


def test_steps_unknown_install_suggests_the_closest(served):
    result = _invoke("steps", "exmaple_plugin")
    assert result.exit_code == 1
    assert (
        "no install 'exmaple_plugin' in 'testenv'; did you mean 'example_plugin'? "
        "Run kizen business-apps list." in " ".join(result.output.split())
    )


def test_steps_unknown_step_lists_the_install_steps(served):
    result = _invoke("steps", "example_plugin", "zzz")
    assert result.exit_code == 1
    assert "'example_plugin' ships no step 'zzz'. Its steps: summarize_records, " in (
        " ".join(result.output.split())
    )


def test_step_detail_json_is_the_manifest_without_its_script(served):
    result = _invoke("steps", "example_plugin", "post_note", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert "script" not in data["step"]
    assert data["step"]["script_runtime"] == "python-3-13"
    assert data["spec_block"] == {
        "plugin_app_api_name": "example_plugin",
        "action_step_api_name": "post_note",
        "inputs": [
            {"name": "note", "input_type": "static_value", "static_value": "<value>"}
        ],
        "outputs": [
            {
                "name": "note_id",
                "output_type": "variable",
                "variable_name": "<variable name>",
            }
        ],
    }


def test_step_detail_table_shows_options_and_the_block(served):
    result = _invoke("steps", "example_plugin", "post_note")
    assert result.exit_code == 0, result.output
    assert "Posts a note to the record." in result.stdout
    assert "plain, formal" in result.stdout
    assert "action_plugin_code_step:" in result.stdout
    assert '"static_value": "<value>"' in result.stdout
    assert "def run" not in result.stdout


# --- plan-time checks ------------------------------------------------------


def _spec(block: dict) -> dict:
    return {
        "api_name": "plugin_checks",
        "name": "Plugin Checks",
        "type": "global",
        "steps": [
            {
                "key": "init",
                "step_type": "initialize_variable",
                "order": 0,
                "parent_key": None,
                "action_initialize_variable": {
                    "sources": [],
                    "variable": {"name": "out", "data_type": "string"},
                },
            },
            {
                "key": "post",
                "step_type": "plugin_code_step",
                "order": 1,
                "parent_key": "init",
                "action_plugin_code_step": {
                    "plugin_app_api_name": "example_plugin",
                    "action_step_api_name": "post_note",
                    **block,
                },
            },
        ],
    }


NOTE_IN = {"name": "note", "input_type": "static_value", "static_value": "hi"}
NOTE_OUT = {"name": "note_id", "output_type": "variable", "variable_name": "out"}


def _build(spec: dict) -> dict:
    return _build_automation_payload(AutomationDef.model_validate(spec), LiveContext())


@pytest.mark.parametrize(
    ("block", "message"),
    [
        (
            {"plugin_app_api_name": "exmaple_plugin"},
            "no install 'exmaple_plugin' in 'testenv'; did you mean 'example_plugin'? "
            "Run kizen business-apps list.",
        ),
        (
            {"action_step_api_name": "post_notes"},
            "'example_plugin' ships no step 'post_notes'; did you mean 'post_note'? "
            "Run kizen business-apps steps example_plugin.",
        ),
        (
            {"inputs": [], "outputs": []},
            "'post_note' needs input 'note', output 'note_id', which the step "
            "doesn't bind. Run kizen business-apps steps example_plugin post_note.",
        ),
        (
            {"inputs": [{**NOTE_IN, "name": "notes"}]},
            "'post_note' needs input 'note', which the step doesn't bind. It binds "
            "'notes', which 'post_note' doesn't take. Run kizen business-apps "
            "steps example_plugin post_note.",
        ),
    ],
    ids=["install", "step", "required", "misspelled"],
)
def test_plugin_step_kizen_would_refuse_is_a_plan_error(
    patch_live_lookups, block, message
):
    with pytest.raises(PlanError) as e:
        _build(_spec({"inputs": [NOTE_IN], "outputs": [NOTE_OUT], **block}))
    assert message in str(e.value)


def test_an_unknown_input_or_output_name_is_a_warning(patch_live_lookups):
    spec = _spec(
        {
            "inputs": [NOTE_IN, {**NOTE_IN, "name": "tones"}],
            "outputs": [NOTE_OUT, {**NOTE_OUT, "name": "extra"}],
        }
    )
    warnings = plan_create_automation(spec).operations[0].preview["warnings"]
    assert warnings == [
        "step 'post': plugin step 'post_note' takes no input 'tones'; did you mean "
        "'tone'? Kizen saves it, but the step never receives it.",
        "step 'post': plugin step 'post_note' takes no output 'extra'. Kizen saves "
        "it, but the step never receives it.",
    ]


def test_a_valid_plugin_step_has_no_warning(patch_live_lookups):
    spec = _spec({"inputs": [NOTE_IN], "outputs": [NOTE_OUT]})
    assert "warnings" not in plan_create_automation(spec).operations[0].preview


def test_a_step_pinned_to_a_preview_is_not_checked(patch_live_lookups):
    block = {"action_step_api_name": "not_shipped", "preview_user_id": "u-1"}
    step = _build(_spec(block))["steps"][1]
    assert step["action_plugin_code_step"]["action_step_api_name"] == "not_shipped"


def test_a_failed_bootstrap_read_skips_the_checks(patch_live_lookups, monkeypatch):
    monkeypatch.setattr(LiveContext, "plugin_installs", lambda self: None)
    payload = _build(_spec({"action_step_api_name": "not_shipped"}))
    assert plugin_binding_warnings(payload["steps"], LiveContext()) == []


def test_no_plugin_step_means_no_bootstrap_read(patch_live_lookups, monkeypatch):
    def fail(self):
        raise AssertionError("bootstrap read")

    monkeypatch.setattr(LiveContext, "plugin_installs", fail)
    spec = _spec({})
    spec["steps"].pop()
    plan_create_automation(spec)


@respx.mock
def test_plugin_installs_reads_once_and_returns_none_on_an_api_error():
    route = respx.get(BOOTSTRAP_URL).respond(status_code=403, json={"detail": "no"})
    ctx = ma.LiveContext()
    assert ctx.plugin_installs() is None
    assert ctx.plugin_installs() is None
    assert route.call_count == 1


@pytest.fixture
def with_apps(patch_live_lookups, monkeypatch):
    apps = load_fixture("business_apps/apps.json")["results"]
    monkeypatch.setattr(LiveContext, "business_apps", lambda self: apps)


def test_a_business_app_base_api_name_gets_its_full_name(with_apps):
    # Kizen 400s the base_api_name: "Plugin app with api_name ... does not
    # exist" (confirmed live 2026-12-03).
    with pytest.raises(PlanError) as e:
        _build(_spec({"plugin_app_api_name": "field_tools"}))
    assert (
        "no install 'field_tools' in 'testenv'; a business app takes its full "
        "api_name, 'field_tools_a1b2c3'. Run kizen business-apps list."
    ) in str(e.value)


def test_a_business_app_in_the_viewer_preview_is_not_checked(with_apps):
    block = {"plugin_app_api_name": "draft_app_a1b2c3"}
    step = _build(_spec(block))["steps"][1]
    assert step["action_plugin_code_step"]["plugin_app_api_name"] == "draft_app_a1b2c3"


def test_an_empty_bootstrap_skips_the_checks(monkeypatch):
    monkeypatch.setattr(ma, "read_installs", lambda: ({}, []))
    assert ma.LiveContext().plugin_installs() is None


def test_diff_warns_about_a_plugin_step_kizen_would_refuse(patch_live_lookups):
    from kizen_builder.tools.planners.automations import diff_automation
    from tests.test_automation_payloads import _reproduced_plugin_spec

    spec = _reproduced_plugin_spec(
        load_fixture("automations/plugin_code_steps.raw.json")
    )
    spec["steps"][1]["action_plugin_code_step"]["action_step_api_name"] = "post_notes"
    warnings = diff_automation(spec)["warnings"]
    assert (
        "plugin_code_step step 'with_fields': 'example_plugin' ships no step "
        "'post_notes'; did you mean 'post_note'? Run kizen business-apps steps "
        "example_plugin."
    ) in warnings


def test_steps_edit_warns_about_the_edited_plugin_step(patch_live_lookups):
    from kizen_builder.tools.automations import normalize_step_patch
    from kizen_builder.translate import live_to_payload

    payload = live_to_payload(load_fixture("automations/plugin_code_steps.raw.json"))
    key = next(s["key"] for s in payload["steps"] if s["type"] == "plugin_code_step")
    block = {
        "plugin_app_api_name": "example_plugin",
        "action_step_api_name": "convert_to_pdf",
        "inputs": [NOTE_IN],
    }
    warnings: list[str] = []
    normalize_step_patch(
        {"action_plugin_code_step": block},
        key,
        "plugin_code_step",
        payload,
        "client_client",
        warnings,
    )
    assert warnings == [
        f"step '{key}': plugin step 'convert_to_pdf' takes no input 'note'. Kizen "
        "saves it, but the step never receives it."
    ]


# --- list: business-app columns, --own, apps bootstrap leaves out -----------

APPS = load_fixture("business_apps/apps.json")["results"]
HIDDEN_APPS = [
    {
        "api_name": "hidden_app_a1b2c3",
        "base_api_name": "hidden_app",
        "name": "Hidden App",
        "status": "preview",
        "live_version": None,
        "has_releases": False,
        "versions": [],
    },
    {
        "api_name": "off_app_a1b2c3",
        "base_api_name": "off_app",
        "name": "Off App",
        "status": "disabled",
        "live_version": "4",
        "has_releases": True,
        "versions": [],
    },
    {
        "api_name": "other_app_a1b2c3",
        "base_api_name": "other_app",
        "name": "Other App",
        "status": "live",
        "live_version": "3",
        "has_releases": True,
        "versions": [],
    },
]


@pytest.fixture
def with_hidden(served):
    served.get(APPS_URL).respond(json={"next": None, "results": APPS + HIDDEN_APPS})
    return served


def test_list_json_has_status_and_base_name_on_business_apps_only(served):
    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    rows = {r["api_name"]: r for r in json.loads(result.stdout)}
    assert rows["field_tools_a1b2c3"]["status"] == "live"
    assert rows["draft_app_a1b2c3"]["status"] == "preview"
    assert rows["draft_app_a1b2c3"]["base_api_name"] == "draft_app"
    for plugin in ("example_plugin", "example_plugin_preview_some_branch", "kizen_ai"):
        assert "status" not in rows[plugin]
        assert "base_api_name" not in rows[plugin]


def test_list_csv_appends_the_new_columns(served):
    result = _invoke("list", "-o", "csv")
    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "api_name,name,kind,version,steps,base_api_name,status"
    assert "field_tools_a1b2c3,Field Tools,business app,2,0,field_tools,live" in lines
    # Plugin rows leave both new columns empty.
    assert "kizen_ai,Kizen AI,plugin,1.2.0,0,," in lines


def test_list_table_shows_the_new_columns(served):
    result = _invoke("list")
    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert lines[1] == (
        "| api_name | name | kind | version | steps | base_api_name | status |"
    )
    assert (
        "| field_tools_a1b2c3 | Field Tools | business app | 2 | 0 | field_tools "
        "| live |" in lines
    )
    assert "| kizen_ai | Kizen AI | plugin | 1.2.0 | 0 |  |  |" in lines


def test_list_own_keeps_only_business_apps(served):
    result = _invoke("list", "--own", "--json")
    assert result.exit_code == 0, result.output
    assert [r["api_name"] for r in json.loads(result.stdout)] == [
        "draft_app_a1b2c3",
        "field_tools_a1b2c3",
    ]


def test_list_adds_apps_bootstrap_leaves_out(with_hidden):
    result = _invoke("list", "--own", "--json")
    assert result.exit_code == 0, result.output
    rows = {r["api_name"]: r for r in json.loads(result.stdout)}
    assert list(rows) == [
        "draft_app_a1b2c3",
        "field_tools_a1b2c3",
        "hidden_app_a1b2c3",
        "off_app_a1b2c3",
        "other_app_a1b2c3",
    ]
    assert rows["hidden_app_a1b2c3"]["name"] == "Hidden App"
    assert rows["hidden_app_a1b2c3"]["kind"] == "business app"
    assert rows["off_app_a1b2c3"]["status"] == "disabled"
    assert rows["off_app_a1b2c3"]["version"] == "4"
    assert rows["other_app_a1b2c3"]["base_api_name"] == "other_app"
    assert rows["hidden_app_a1b2c3"]["steps"] is None
    assert rows["field_tools_a1b2c3"]["steps"] == 0


def test_list_piped_json_preserves_unknown_and_known_step_counts(
    with_hidden, monkeypatch
):
    monkeypatch.setenv("KIZEN_OUTPUT", "agent")
    result = _invoke("list", "--json")
    assert result.exit_code == 0, result.output
    rows = {r["api_name"]: r for r in json.loads(result.stdout)}
    assert "base_api_name" not in rows["example_plugin"]
    assert "status" not in rows["example_plugin"]
    assert rows["hidden_app_a1b2c3"]["steps"] is None
    assert rows["hidden_app_a1b2c3"]["version"] == ""
    assert rows["field_tools_a1b2c3"]["steps"] == 0


def test_list_csv_prints_an_unknown_step_count_as_empty(with_hidden):
    result = _invoke("list", "-o", "csv")
    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert "hidden_app_a1b2c3,Hidden App,business app,,,hidden_app,preview" in lines
    assert "off_app_a1b2c3,Off App,business app,4,,off_app,disabled" in lines
    assert "None" not in result.stdout


def test_list_table_prints_an_unknown_step_count_as_empty(with_hidden):
    result = _invoke("list", "--own")
    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert (
        "| hidden_app_a1b2c3 | Hidden App | business app |  |  | hidden_app "
        "| preview |" in lines
    )
    assert (
        "| off_app_a1b2c3 | Off App | business app | 4 |  | off_app | disabled |"
        in (lines)
    )
    assert "None" not in result.stdout


def test_list_with_steps_leaves_out_apps_bootstrap_lacks(with_hidden):
    result = _invoke("list", "--with-steps", "--json")
    assert result.exit_code == 0, result.output
    names = [r["api_name"] for r in json.loads(result.stdout)]
    assert names == ["example_plugin", "example_plugin_preview_some_branch"]


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("off_app", "'off_app' is disabled; its steps aren't available."),
        (
            "hidden_app_a1b2c3",
            "'hidden_app_a1b2c3' is a business app whose steps aren't visible to "
            "this user: its preview isn't in use for them.",
        ),
        (
            "other_app",
            "'other_app' is a business app that isn't among this user's installs; "
            "its steps aren't available.",
        ),
    ],
    ids=["disabled", "preview", "published"],
)
def test_steps_on_an_app_bootstrap_lacks_explains_by_status(with_hidden, ref, message):
    result = _invoke("steps", ref)
    assert result.exit_code == 1
    text = " ".join(result.output.split())
    assert message in text
    assert "business-apps list" not in text


# --- API wrappers ------------------------------------------------------------

INSTALLS_URL = f"{FAKE_BASE_URL}/api/external-integrations/business-plugin-apps"
FIELD_TOOLS_ID = "5a1e0000-0000-4000-8000-000000000001"
DRAFT_APP_ID = "5a1e0000-0000-4000-8000-000000000002"
ASSETS_URL = f"{INSTALLS_URL}/{FIELD_TOOLS_ID}/assets"
RELATED_URL = f"{FAKE_BASE_URL}/api/external-integrations/assets"
NOT_FOUND = {"detail": "No BusinessPluginApp matches the given query."}


def _client() -> KizenClient:
    return KizenClient(load_env_config())


@respx.mock
def test_list_business_plugin_apps_returns_the_bare_list():
    route = respx.get(INSTALLS_URL).respond(
        json=load_fixture("business_apps/installs.json")
    )
    with _client() as client:
        rows = plugins_api.list_business_plugin_apps(client)
    assert route.call_count == 1
    assert [r["source"] for r in rows] == ["business", "business", "marketplace"]


@respx.mock
def test_list_app_assets_unwraps_assets_and_sends_the_type():
    route = respx.get(ASSETS_URL).respond(
        json=load_fixture("business_apps/assets.json")
    )
    with _client() as client:
        rows = plugins_api.list_app_assets(client, FIELD_TOOLS_ID, "custom_object")
        plugins_api.list_app_assets(client, FIELD_TOOLS_ID)
    assert [r["api_name"] for r in rows] == ["pets", "pet_charts", None, None]
    assert route.calls[0].request.url.params["asset_type"] == "custom_object"
    assert "asset_type" not in route.calls[1].request.url.params


@respx.mock
def test_add_app_asset_posts_the_body():
    body = {"asset_type": "custom_object", "asset": "pets"}
    link = load_fixture("business_apps/assets.json")["assets"][0]
    route = respx.post(ASSETS_URL).respond(
        status_code=201, json={**link, "origin": "manual"}
    )
    with _client() as client:
        result = plugins_api.add_app_asset(client, FIELD_TOOLS_ID, body)
    assert request_json(route) == body
    assert result["origin"] == "manual"


@respx.mock
def test_remove_app_asset_sends_the_json_body_with_the_delete():
    body = {"asset_type": "custom_object", "asset": "pets"}
    route = respx.delete(ASSETS_URL).respond(status_code=204)
    with _client() as client:
        plugins_api.remove_app_asset(client, FIELD_TOOLS_ID, body)
    assert route.calls.last.request.method == "DELETE"
    assert request_json(route) == body


@respx.mock
def test_related_assets_sends_the_params_and_unwraps_related():
    route = respx.get(RELATED_URL).respond(
        json=load_fixture("business_apps/related.json")
    )
    with _client() as client:
        rows = plugins_api.related_assets(
            client, "custom_object", "pets", related_type="business_plugin_app"
        )
        plugins_api.related_assets(client, "custom_object", "pets")
    assert rows[0]["api_name"] == "field_tools_a1b2c3"
    assert dict(route.calls[0].request.url.params) == {
        "asset_type": "custom_object",
        "asset": "pets",
        "related_type": "business_plugin_app",
    }
    assert "related_type" not in route.calls[1].request.url.params


# --- type map ----------------------------------------------------------------


def test_cli_asset_type_maps_back_and_passes_an_unknown_type_through():
    assert ba_tools.cli_asset_type("custom_object") == "object"
    assert ba_tools.cli_asset_type("agentic_workflow") == "automation"
    assert ba_tools.cli_asset_type("brand_new_type") == "brand_new_type"
    assert len(ba_tools.ASSET_TYPES) == len(ba_tools.API_ASSET_TYPES) == 17
    assert set(ba_tools.ASSET_TYPES) >= ba_tools.NAME_ONLY_TYPES


# --- resolve_business_app ----------------------------------------------------


@pytest.fixture
def installs() -> respx.MockRouter:
    with respx.mock as router:
        router.get(INSTALLS_URL).respond(
            json=load_fixture("business_apps/installs.json")
        )
        router.get(APPS_URL).respond(json=load_fixture("business_apps/apps.json"))
        yield router


def _resolve(ref: str) -> dict:
    with _client() as client:
        return ba_tools.resolve_business_app(client, FAKE_BUSINESS_ID, ref)


EXPECTED_FIELD_TOOLS = {
    "id": FIELD_TOOLS_ID,
    "api_name": "field_tools_a1b2c3",
    "base_api_name": "field_tools",
    "name": "Field Tools",
    "status": "live",
}


@pytest.mark.parametrize(
    "ref",
    [
        FIELD_TOOLS_ID,
        FIELD_TOOLS_ID.upper(),
        FIELD_TOOLS_ID.replace("-", ""),
        "field_tools_a1b2c3",
        "field_tools",
    ],
    ids=["uuid", "upper-uuid", "bare-uuid", "api_name", "base_api_name"],
)
def test_resolve_business_app_matches_each_kind_of_ref(installs, ref):
    assert _resolve(ref) == EXPECTED_FIELD_TOOLS


def test_resolve_business_app_refuses_a_marketplace_install(installs):
    with pytest.raises(LookupError) as e:
        _resolve("example_plugin")
    assert str(e.value) == (
        "'example_plugin' is a marketplace install; only business apps can have assets."
    )


def test_resolve_business_app_names_both_apps_a_ref_matches(installs):
    clash = {
        "api_name": "tools_d4e5f6",
        "base_api_name": "field_tools_a1b2c3",
        "name": "Clashing Tools",
        "status": "live",
    }
    installs.get(APPS_URL).respond(json={"next": None, "results": [*APPS, clash]})
    other = {
        "id": "5a1e0000-0000-4000-8000-000000000009",
        "source": "business",
        "plugin_app": {"api_name": "tools_d4e5f6"},
    }
    installs.get(INSTALLS_URL).respond(
        json=[*load_fixture("business_apps/installs.json"), other]
    )
    with pytest.raises(LookupError) as e:
        _resolve("field_tools_a1b2c3")
    message = str(e.value)
    assert "'field_tools_a1b2c3' matches more than one app" in message
    assert f"field_tools_a1b2c3 ({FIELD_TOOLS_ID})" in message
    assert "tools_d4e5f6 (5a1e0000-0000-4000-8000-000000000009)" in message
    assert "Use the install UUID." in message


def test_resolve_business_app_miss_suggests_the_closest(installs):
    with pytest.raises(LookupError) as e:
        _resolve("field_tool")
    assert str(e.value) == (
        "no business app 'field_tool'; did you mean 'field_tools'? "
        "Run kizen business-apps list --own."
    )


def test_resolve_business_app_miss_by_uuid(installs):
    with pytest.raises(LookupError) as e:
        _resolve("5a1e0000-0000-4000-8000-0000000000ff")
    assert "no business app '5a1e0000-0000-4000-8000-0000000000ff'" in str(e.value)


NO_INSTALL = "is a business app with no install this user can see"


def test_resolve_business_app_with_no_visible_install(installs):
    installs.get(INSTALLS_URL).respond(
        json=load_fixture("business_apps/installs.json")[:1]
    )
    with pytest.raises(LookupError) as e:
        _resolve("draft_app")
    assert str(e.value) == (
        f"'draft_app' {NO_INSTALL}; its assets can't be read or changed."
    )


def test_resolve_business_app_when_the_installs_list_is_empty(installs):
    installs.get(INSTALLS_URL).respond(json=[])
    with pytest.raises(LookupError) as e:
        _resolve("field_tools")
    assert NO_INSTALL in str(e.value)


def test_resolve_business_app_install_without_an_apps_list_row(installs):
    orphan = {
        "id": "5a1e0000-0000-4000-8000-000000000007",
        "source": "business",
        "plugin_app": {"api_name": "orphan_app_a1b2c3", "name": "Orphan App"},
    }
    installs.get(INSTALLS_URL).respond(json=[orphan])
    assert _resolve("orphan_app_a1b2c3") == {
        "id": orphan["id"],
        "api_name": "orphan_app_a1b2c3",
        "base_api_name": None,
        "name": "Orphan App",
        "status": None,
    }


# --- assets ------------------------------------------------------------------


@pytest.fixture
def assets(installs) -> respx.MockRouter:
    installs.get(ASSETS_URL).respond(json=load_fixture("business_apps/assets.json"))
    return installs


def test_assets_json_maps_each_link_for_display(assets):
    result = _invoke("assets", "field_tools", "--json")
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert [(r["type"], r["name"], r["origin"]) for r in rows] == [
        ("object", "Pets", "automatic"),
        ("chart-group", "Pet Charts", "manual"),
        ("filter-group", "Friendly Pets", "manual"),
        ("role", "Pet Sitter", "import"),
    ]
    object_id = "0b1e0000-0000-4000-8000-000000000001"
    assert rows[1]["object_id"] == object_id
    assert rows[2]["object_id"] == object_id
    assert "object_id" not in rows[0]
    assert "object_id" not in rows[3]
    assert rows[0]["id"] == object_id
    # Resolution reads the installs and apps lists; the asset route takes the UUID.
    assert assets.routes[2].call_count == 1


@pytest.mark.parametrize(
    ("cli_type", "api_type"),
    [
        ("object", "custom_object"),
        ("automation", "agentic_workflow"),
        ("secret", "integration_secret"),
        ("filter-group", "filter_group"),
    ],
)
def test_assets_type_sends_the_api_asset_type(assets, cli_type, api_type):
    result = _invoke("assets", "field_tools", "--type", cli_type, "--json")
    assert result.exit_code == 0, result.output
    assert assets.routes[2].calls.last.request.url.params["asset_type"] == api_type


def test_assets_shows_an_unknown_api_type_as_itself(installs):
    link = {
        "asset_type": "brand_new_type",
        "id": "0b1e0000-0000-4000-8000-000000000009",
        "api_name": "something",
        "name": "Something",
        "context": {},
        "origin": "manual",
    }
    installs.get(ASSETS_URL).respond(json={"assets": [link]})
    result = _invoke("assets", "field_tools", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["type"] == "brand_new_type"


def test_assets_csv_has_every_column(assets):
    result = _invoke("assets", "field_tools", "-o", "csv")
    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "type,name,api_name,origin,id,object_id"
    assert (
        lines[1] == "object,Pets,pets,automatic,0b1e0000-0000-4000-8000-000000000001,"
    )
    assert lines[3].startswith("filter-group,Friendly Pets,,manual,")
    assert lines[3].endswith(",0b1e0000-0000-4000-8000-000000000001")


def test_assets_table_renders_when_piped(assets):
    result = _invoke("assets", "field_tools", "-o", "table")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == [
        "Assets linked to field_tools_a1b2c3:",
        "| type | name | api_name | origin | id |",
        "| object | Pets | pets | automatic | 0b1e0000-0000-4000-8000-000000000001 |",
        "| chart-group | Pet Charts | pet_charts | manual "
        "| 0b1e0000-0000-4000-8000-000000000002 |",
        "| filter-group | Friendly Pets |  | manual "
        "| 0b1e0000-0000-4000-8000-000000000003 |",
        "| role | Pet Sitter |  | import | 0b1e0000-0000-4000-8000-000000000004 |",
    ]


def test_assets_output_json_matches_json_flag(assets):
    result = _invoke("assets", "field_tools", "-o", "json")
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert rows[0] == {
        "type": "object",
        "name": "Pets",
        "api_name": "pets",
        "origin": "automatic",
        "id": "0b1e0000-0000-4000-8000-000000000001",
    }
    assert len(rows) == 4


def test_assets_table_with_no_links(installs):
    installs.get(ASSETS_URL).respond(json={"assets": []})
    result = _invoke("assets", "field_tools")
    assert result.exit_code == 0, result.output
    assert "No linked assets." in result.stdout


def test_assets_unknown_app_suggests_the_closest_without_an_asset_read(assets):
    result = _invoke("assets", "field_tool")
    assert result.exit_code == 1
    assert (
        "error: no business app 'field_tool'; did you mean 'field_tools'? "
        "Run kizen business-apps list --own." in " ".join(result.output.split())
    )
    assert not assets.routes[2].called


def test_assets_on_a_marketplace_install_is_refused_before_any_asset_read(assets):
    result = _invoke("assets", "example_plugin")
    assert result.exit_code == 1
    assert "only business apps can have assets" in " ".join(result.output.split())
    assert not assets.routes[2].called


def test_assets_404_from_the_route_names_the_business_app(installs):
    installs.get(ASSETS_URL).respond(status_code=404, json=NOT_FOUND)
    result = _invoke("assets", "field_tools")
    assert result.exit_code == 1
    assert (
        "error: business app 'field_tools' not found: No BusinessPluginApp "
        "matches the given query." in " ".join(result.output.split())
    )


def test_assets_400_for_a_marketplace_app_surfaces_as_an_http_error(installs):
    installs.get(ASSETS_URL).respond(
        status_code=400, json={"detail": "Assets are only supported for business apps."}
    )
    result = _invoke("assets", "field_tools")
    assert result.exit_code == 1
    assert "error: HTTP 400" in result.output


def test_assets_unknown_type_is_a_usage_error(assets):
    result = _invoke("assets", "field_tools", "--type", "objekt")
    assert result.exit_code == 2
    assert assets.calls.call_count == 0


# --- for -----------------------------------------------------------------------


@pytest.fixture
def related() -> respx.MockRouter:
    with respx.mock as router:
        router.get(RELATED_URL).respond(json=load_fixture("business_apps/related.json"))
        yield router


def test_for_sends_the_api_type_the_asset_and_the_related_type(related):
    result = _invoke("for", "object", "pets", "--json")
    assert result.exit_code == 0, result.output
    params = dict(related.routes[0].calls.last.request.url.params)
    assert params == {
        "asset_type": "custom_object",
        "asset": "pets",
        "related_type": "business_plugin_app",
    }
    assert json.loads(result.stdout) == [
        {
            "name": "field_tools_a1b2c3",
            "api_name": "field_tools_a1b2c3",
            "origin": "automatic",
            "id": FIELD_TOOLS_ID,
        }
    ]


def test_for_csv(related):
    result = _invoke("for", "object", "pets", "-o", "csv")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == [
        "name,api_name,origin",
        "field_tools_a1b2c3,field_tools_a1b2c3,automatic",
    ]


def test_for_table_renders_when_piped(related):
    result = _invoke("for", "object", "pets", "-o", "table")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == [
        "Business apps linked to object pets:",
        "| name | api_name | origin |",
        "| field_tools_a1b2c3 | field_tools_a1b2c3 | automatic |",
    ]


def test_for_output_json(related):
    result = _invoke("for", "object", "pets", "-o", "json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {
            "name": "field_tools_a1b2c3",
            "api_name": "field_tools_a1b2c3",
            "origin": "automatic",
            "id": FIELD_TOOLS_ID,
        }
    ]


def test_for_table_with_no_links(related):
    related.get(RELATED_URL).respond(json={"related": []})
    result = _invoke("for", "object", "pets")
    assert result.exit_code == 0, result.output
    assert "No business app links this asset." in result.stdout


def test_for_resolves_a_name_only_type_to_its_uuid(related):
    role_id = "0b1e0000-0000-4000-8000-000000000004"
    roles = related.get(f"{FAKE_BASE_URL}/api/role").respond(
        json={"next": None, "results": [{"id": role_id, "name": "Pet Sitter"}]}
    )
    result = _invoke("for", "role", "Pet Sitter", "--json")
    assert result.exit_code == 0, result.output
    assert roles.called
    params = related.routes[0].calls.last.request.url.params
    assert params["asset_type"] == "role"
    assert params["asset"] == role_id


def test_for_sends_a_uuid_without_resolving_it(related):
    group_id = "0B1E0000-0000-4000-8000-000000000003"
    result = _invoke("for", "filter-group", group_id, "--json")
    assert result.exit_code == 0, result.output
    params = related.routes[0].calls.last.request.url.params
    assert params["asset"] == group_id.lower()
    assert params["asset_type"] == "filter_group"


def test_for_filter_group_by_name_needs_object(related):
    result = _invoke("for", "filter-group", "Friendly Pets")
    assert result.exit_code == 2
    assert "--object" in Text.from_ansi(result.output).plain
    assert related.calls.call_count == 0


def test_for_unknown_type_is_a_usage_error(related):
    result = _invoke("for", "objekt", "pets")
    assert result.exit_code == 2
    assert related.calls.call_count == 0


def test_for_unknown_asset_surfaces_the_400(related):
    related.get(RELATED_URL).respond(
        status_code=400, json={"asset": "Custom Object 'nope' not found."}
    )
    result = _invoke("for", "object", "nope")
    assert result.exit_code == 1
    assert "error: HTTP 400" in result.output


def test_for_404_names_the_asset(related):
    related.get(RELATED_URL).respond(status_code=404, json={"detail": "Not found."})
    result = _invoke("for", "object", "pets")
    assert result.exit_code == 1
    assert "error: object 'pets' not found: Not found." in " ".join(
        result.output.split()
    )


# --- secrets ---------------------------------------------------------------

_BOTH = [{"name": "example_plugin__api_id"}, {"name": "example_plugin__api_key"}]


@pytest.fixture
def declares_secrets(patch_live_lookups, monkeypatch):
    """`post_note` declares two secrets, both on the business. Returns the
    names on the business, for a test to change."""
    bootstrap = load_fixture("business_apps/bootstrap.json")
    for step in bootstrap["example_plugin"]["automation_action_configs"]:
        if step["action_step_api_name"] == "post_note":
            step["secrets"] = ["api_id", "api_key"]
    names = {s["name"] for s in _BOTH} | {"other"}
    monkeypatch.setattr(LiveContext, "plugin_installs", lambda self: bootstrap)
    monkeypatch.setattr(LiveContext, "integration_secret_names", lambda self: names)
    return names


def _bound(**block) -> dict:
    return _spec({"inputs": [NOTE_IN], "outputs": [NOTE_OUT], **block})


def _planned_secrets(spec: dict) -> tuple[list, dict]:
    (op,) = plan_create_automation(spec).operations
    return op.payload["steps"][1]["action_plugin_code_step"]["secrets"], op.preview


def test_a_new_plugin_step_gets_its_declared_secrets(declares_secrets):
    secrets, preview = _planned_secrets(_bound())
    assert secrets == _BOTH
    assert preview["defaults"] == [
        "step 'post' secrets: 'example_plugin__api_id', 'example_plugin__api_key' "
        "(its app declares them)"
    ]
    assert "warnings" not in preview


def test_a_declared_secret_not_on_the_business_is_a_warning(declares_secrets):
    declares_secrets.discard("example_plugin__api_key")
    secrets, preview = _planned_secrets(_bound())
    assert secrets == _BOTH[:1]
    assert preview["warnings"] == [
        "step 'post': its app declares secret 'example_plugin__api_key', which "
        "isn't on 'testenv', so the step runs without it."
    ]


def test_unreadable_business_secrets_are_a_warning(declares_secrets, monkeypatch):
    monkeypatch.setattr(LiveContext, "integration_secret_names", lambda self: None)
    secrets, preview = _planned_secrets(_bound())
    assert secrets == []
    assert "can't be read" in preview["warnings"][0]


@pytest.mark.parametrize("given", [[], ["other"]])
def test_an_explicit_secrets_list_is_sent_as_given(declares_secrets, given):
    secrets, preview = _planned_secrets(_bound(secrets=given))
    assert secrets == [{"name": n} for n in given]
    assert "defaults" not in preview


def test_a_step_pinned_to_a_preview_gets_no_secrets(declares_secrets):
    secrets, _ = _planned_secrets(_bound(preview_user_id="u-1"))
    assert secrets == []


def test_steps_add_fills_secrets_and_warns(declares_secrets):
    from kizen_builder.tools.automations import build_wire_step

    declares_secrets.discard("example_plugin__api_key")
    payload = _build(_bound())
    step = {k: v for k, v in _bound()["steps"][1].items() if k != "key"}
    warnings: list[str] = []
    wire = build_wire_step(step, payload, None, warnings)
    assert wire["action_plugin_code_step"]["secrets"] == _BOTH[:1]
    assert "'example_plugin__api_key'" in warnings[0]


@pytest.mark.parametrize(
    ("block", "sent"), [({}, [{"name": "other"}]), ({"secrets": []}, [])]
)
def test_steps_edit_keeps_live_secrets_left_out(declares_secrets, block, sent):
    from kizen_builder.tools.automations import normalize_step_patch

    payload = _build(_bound(secrets=["other"]))
    cfg = "action_plugin_code_step"
    patch = {cfg: {**_bound()["steps"][1][cfg], **block}}
    out = normalize_step_patch(patch, "post", "plugin_code_step", payload, None)
    assert out[cfg]["secrets"] == sent


@pytest.mark.parametrize(
    ("live", "sent"),
    [
        ({"action_step_api_name": "convert_to_pdf"}, _BOTH),
        ({"plugin_app_api_name": "field_tools_a1b2c3"}, _BOTH),
        ({"preview_user_id": "u-1"}, _BOTH),
        ({}, [{"name": "other"}]),
    ],
    ids=["step", "app", "from_preview", "same"],
)
def test_steps_edit_fills_a_step_pointed_at_another(declares_secrets, live, sent):
    """Only the same step of the same app keeps its live secrets."""
    from kizen_builder.tools.automations import normalize_step_patch

    cfg = "action_plugin_code_step"
    payload = _build(_bound(secrets=["other"]))
    payload["steps"][1][cfg].update(live)
    patch = {cfg: _bound()["steps"][1][cfg]}
    out = normalize_step_patch(patch, "post", "plugin_code_step", payload, None)
    assert out[cfg]["secrets"] == sent


@pytest.fixture
def served_arrays() -> respx.MockRouter:
    """`post_note` with an array input and output, and a declared secret."""
    bootstrap = load_fixture("business_apps/bootstrap.json")
    step = next(
        s
        for s in bootstrap["example_plugin"]["automation_action_configs"]
        if s["action_step_api_name"] == "post_note"
    )
    step["secrets"] = ["api_key"]
    step["inputs"][0]["is_list"] = step["outputs"][0]["is_list"] = True
    step["inputs"][1]["required"] = True
    with respx.mock as router:
        router.get(BOOTSTRAP_URL).respond(json=bootstrap)
        yield router


def test_step_detail_shows_secrets_and_arrays(served_arrays):
    result = _invoke("steps", "example_plugin", "post_note", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["step"]["secrets"] == ["api_key"]
    assert data["step"]["outputs"][0]["is_list"] is True
    note, tone = data["spec_block"]["inputs"]
    assert note["is_list"] is True
    assert "is_list" not in tone
    assert data["spec_block"]["outputs"][0]["is_list"] is True

    table = _invoke("steps", "example_plugin", "post_note")
    assert "secrets: api_key" in table.stdout
    assert table.stdout.count("is_list") == 4  # two table headers, two bindings


def test_steps_list_json_carries_secrets_and_output_arrays(served_arrays):
    result = _invoke("steps", "example_plugin", "--json")
    post = next(
        s
        for s in json.loads(result.stdout)["steps"]
        if s["action_step_api_name"] == "post_note"
    )
    assert post["secrets"] == ["api_key"]
    assert post["outputs"][0]["is_list"] is True
