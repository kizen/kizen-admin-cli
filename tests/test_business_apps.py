"""`kizen business-apps` and the plan-time checks on plugin_code_step, against
`tests/fixtures/business_apps/` (bootstrap shape confirmed live 2026-12-03)."""

from __future__ import annotations

import json

import pytest
import respx
from typer.testing import CliRunner

import kizen_builder.cli as cli
from kizen_builder.models.spec import AutomationDef
from kizen_builder.tools.planners import automations as ma
from kizen_builder.tools.planners.automations import (
    LiveContext,
    _build_automation_payload,
    plan_create_automation,
    plugin_binding_warnings,
)
from kizen_builder.tools.plans import PlanError
from tests.conftest import FAKE_BASE_URL, FAKE_BUSINESS_ID, load_fixture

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
    assert lines[0] == "api_name,name,kind,version,steps"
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
