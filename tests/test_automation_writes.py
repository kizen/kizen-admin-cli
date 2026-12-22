"""Automation writes that bypass `apply_plan`: the step-patch GET→PUT loop,
`roundtrip`, and the one-field patches (`activate`/`deactivate`/`move`).

respx serves `two_code_steps.raw.json` (revision 2, inactive, at the root
folder) as the live automation. Its detail GET answers with revision 3 once
the PUT has landed, as the server would. Every test pins the requests made
and the PUT body, so a change to `last_revision`, the request order, or the
id drop on inserted steps fails here offline.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

import kizen_builder.cli as cli
from kizen_builder.tools.automations import (
    build_wire_step,
    patch_steps,
    roundtrip_automation,
)
from kizen_builder.tools.steps import find_step, insert_step, remove_step
from kizen_builder.translate import live_to_payload
from tests.conftest import (
    FAKE_BASE_URL,
    load_fixture,
    mock_automation_lookup,
    plain,
    request_json,
)

runner = CliRunner()

API_NAME = "test_two_code_steps"
AUTO_PATH = "/api/automation2/automations"
FOLDERS_PATH = "/api/automation2/folders"
ROOT_FOLDER = {"id": "44b300c0-ce2c-4c49-a427-44a25f85bfad", "name": "<business_root>"}
INTAKE_FOLDER = {"id": "6f0e8a52-2c1d-4b7e-9a3f-0d5c8e1b7a64", "name": "Intake"}


@pytest.fixture
def live() -> Iterator[SimpleNamespace]:
    raw = load_fixture("automations/two_code_steps.raw.json")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        detail = mock_automation_lookup(raw, mock)
        detail_path = f"{AUTO_PATH}/{raw['id']}"
        put = mock.put(f"{FAKE_BASE_URL}{detail_path}").respond(
            json={**raw, "revision": 3}
        )
        patch = mock.patch(f"{FAKE_BASE_URL}{detail_path}").respond(
            json={**raw, "revision": 3}
        )
        detail.mock(
            side_effect=lambda request: httpx.Response(
                200, json={**raw, "revision": 3} if put.called else raw
            )
        )
        mock.get(f"{FAKE_BASE_URL}{FOLDERS_PATH}").respond(
            json={"results": [ROOT_FOLDER, INTAKE_FOLDER], "next": None}
        )
        move = mock.post(f"{FAKE_BASE_URL}{FOLDERS_PATH}/move").respond(200)
        yield SimpleNamespace(
            mock=mock,
            raw=raw,
            detail=detail,
            put=put,
            patch=patch,
            move=move,
            # The read every patch makes, then the PUT and its re-read. An
            # extra detail GET before the PUT means last_revision was dropped
            # and update_automation re-fetched it.
            read=[("GET", AUTO_PATH), ("GET", detail_path)],
            write=[("PUT", detail_path), ("GET", detail_path)],
            calls=lambda: [(c.request.method, c.request.url.path) for c in mock.calls],
        )


def _s00_id(live: SimpleNamespace) -> str:
    return live.raw["steps"][0]["id"]


def _invoke(*args: str) -> Any:
    return runner.invoke(cli.app, ["automations", *args])


# ---------------------------------------------------------------------------
# patch_steps / roundtrip_automation (tools layer)
# ---------------------------------------------------------------------------


def test_patch_steps_puts_mutated_steps_with_the_read_revision(live) -> None:
    result = patch_steps(
        API_NAME, lambda payload, raw: remove_step(payload, "s01_code_step"), True
    )

    assert live.calls() == live.read + live.write
    body = request_json(live.put)
    assert body["last_revision"] == 2
    assert [s["key"] for s in body["steps"]] == ["s00_code_step"]
    assert result["executed"]
    assert (result["revision_before"], result["revision_after"]) == (2, 3)


def test_step_writes_keep_a_secret_the_business_has_again(live) -> None:
    code = next(s for s in live.raw["steps"] if s["step_type"] == "code_step")
    code["action_code_step"]["secrets"] = [
        {"id": None, "name": n, "deleted": True} for n in ("back", "gone")
    ]
    live.mock.get(f"{FAKE_BASE_URL}/api/integration-secrets").respond(
        json={"results": [{"api_name": "back"}], "next": None}
    )
    for result in (
        patch_steps(API_NAME, lambda payload, raw: None),
        roundtrip_automation(API_NAME),
    ):
        step = next(s for s in result["payload"]["steps"] if s["id"] == code["id"])
        assert step["action_code_step"]["secrets"] == [{"name": "back"}]
        assert ["'gone'" in w for w in result["warnings"]] == [True]


def test_patch_steps_refuses_to_put_an_invalid_graph(live) -> None:
    def dangle(payload: dict[str, Any], raw: dict[str, Any]) -> None:
        find_step(payload, "s01_code_step")["parent_key"] = "nope"

    result = patch_steps(API_NAME, dangle, execute=True)

    assert any("dangling parent_key 'nope'" in p for p in result["validation_problems"])
    assert not result["executed"]
    assert not live.put.called


def test_patch_steps_without_execute_returns_the_mutated_payload(live) -> None:
    result = patch_steps(
        API_NAME, lambda payload, raw: remove_step(payload, "s01_code_step")
    )

    assert not live.put.called
    assert not result["executed"]
    assert [s["key"] for s in result["payload"]["steps"]] == ["s00_code_step"]


def test_inserted_step_drops_a_copied_id(live) -> None:
    payload = live_to_payload(live.raw)
    spec = {"step_type": "stop_execution", "id": _s00_id(live)}
    assert "id" not in build_wire_step(spec, payload, None)

    def insert(payload: dict[str, Any], raw: dict[str, Any]) -> Any:
        wire = build_wire_step(spec, payload, None)
        return insert_step(payload, wire, parent_key="s01_code_step")

    assert patch_steps(API_NAME, insert, execute=True)["executed"]
    steps = request_json(live.put)["steps"]
    assert len(steps) == 3
    assert [s.get("id") for s in steps].count(_s00_id(live)) == 1


def test_roundtrip_without_execute_makes_no_put(live) -> None:
    result = roundtrip_automation(API_NAME)

    assert not live.put.called
    assert not result["executed"]


def test_roundtrip_puts_the_translated_payload_unchanged(live) -> None:
    result = roundtrip_automation(API_NAME, execute=True)

    assert live.calls() == live.read + live.write
    body = request_json(live.put)
    assert body == live_to_payload(live.raw)
    assert body["last_revision"] == 2
    assert (result["revision_before"], result["revision_after"]) == (2, 3)
    assert result["drift"] == []


# ---------------------------------------------------------------------------
# kizen automations steps add / edit / remove
# ---------------------------------------------------------------------------


def test_steps_remove_dry_run_makes_no_put(live) -> None:
    result = _invoke("steps", "remove", API_NAME, "s01_code_step", "--dry-run")

    assert result.exit_code == 0, result.output
    assert not live.put.called


def test_steps_remove_yes_puts_once(live) -> None:
    result = _invoke("steps", "remove", API_NAME, "s01_code_step", "--yes")

    assert result.exit_code == 0, result.output
    body = request_json(live.put)
    assert body["last_revision"] == 2
    assert [s["key"] for s in body["steps"]] == ["s00_code_step"]


def test_steps_add_dry_run_names_the_keys_after_the_write(live, tmp_path) -> None:
    spec = tmp_path / "step.json"
    spec.write_text(json.dumps({"step_type": "stop_execution"}))

    result = _invoke(
        "steps", "add", API_NAME, "--root", "--dry-run", "--spec-file", str(spec)
    )

    assert result.exit_code == 0, result.output
    assert "step key after the write: s00_stop_execution\n" in result.stdout
    assert (
        "keys after the write: s00_stop_execution, s01_code_step, s02_code_step\n"
        in result.stdout
    )


def test_steps_edit_names_the_key_without_listing_unshifted_keys(
    live, tmp_path
) -> None:
    spec = tmp_path / "patch.json"
    spec.write_text(json.dumps({"user_description": "Edited"}))

    result = _invoke(
        "steps",
        "edit",
        API_NAME,
        "s01_code_step",
        "--dry-run",
        "--spec-file",
        str(spec),
    )

    assert result.exit_code == 0, result.output
    assert "step key after the write: s01_code_step\n" in result.stdout
    assert "keys after the write:" not in result.stdout


@pytest.mark.parametrize(
    "args",
    [("add", "--root"), ("edit", "s01_code_step")],
    ids=["add", "edit"],
)
def test_steps_spec_with_a_get_json_stand_in_fails_the_dry_run(
    live, tmp_path, args
) -> None:
    marker = (
        f"<4,812 chars elided; kizen automations steps get {API_NAME} s01_code_step>"
    )
    spec = tmp_path / "step.json"
    spec.write_text(
        json.dumps(
            {
                "step_type": "code_step",
                "action_code_step": {"script": marker, "inputs": [], "outputs": []},
            }
        )
    )

    result = _invoke(
        "steps", args[0], API_NAME, *args[1:], "--dry-run", "--spec-file", str(spec)
    )

    assert result.exit_code == 1, result.output
    assert "action_code_step.script: this is the stand-in" in plain(result.stderr)
    assert f"`kizen automations steps get {API_NAME} s01_code_step`" in plain(
        result.stderr
    )
    assert not live.put.called


def test_steps_remove_lists_the_keys_the_reread_gives(live) -> None:
    survivor = {**live.raw["steps"][1], "order": 0, "parent_step_id": None}
    live.detail.mock(
        side_effect=lambda request: httpx.Response(
            200,
            json={**live.raw, "revision": 3, "steps": [survivor]}
            if live.put.called
            else live.raw,
        )
    )

    result = _invoke("steps", "remove", API_NAME, "s00_code_step", "--yes")

    assert result.exit_code == 0, result.output
    assert "keys now: s00_code_step\n" in result.stdout


def test_steps_remove_without_a_terminal_or_yes_exits_2(live) -> None:
    result = _invoke("steps", "remove", API_NAME, "s01_code_step")

    assert result.exit_code == 2, result.output
    assert not live.put.called


def test_steps_edit_keeps_the_block_and_changes_the_description(live, tmp_path) -> None:
    block = find_step(live_to_payload(live.raw), "s01_code_step")["action_code_step"]
    spec = tmp_path / "patch.json"
    spec.write_text(
        json.dumps({"user_description": "Edited", "action_code_step": block})
    )

    result = _invoke(
        "steps", "edit", API_NAME, "s01_code_step", "--yes", "--spec-file", str(spec)
    )

    assert result.exit_code == 0, result.output
    s01 = find_step(request_json(live.put), "s01_code_step")
    assert s01["user_description"] == "Edited"
    assert s01["action_code_step"] == block


def test_steps_edit_to_a_dangling_parent_exits_1(live, tmp_path) -> None:
    spec = tmp_path / "patch.json"
    spec.write_text(json.dumps({"parent_key": "nope"}))

    result = _invoke(
        "steps", "edit", API_NAME, "s01_code_step", "--yes", "--spec-file", str(spec)
    )

    assert result.exit_code == 1, result.output
    assert not live.put.called


def test_steps_edit_under_an_exit_loop_warns(tmp_path) -> None:
    """Kizen saves a step hung under an exit_loop, but a run never reaches it."""
    raw = load_fixture("automations/nested_loops.raw.json")
    spec = tmp_path / "patch.json"
    spec.write_text(json.dumps({"parent_key": "s09_exit_loop", "parent_yes_no": ""}))
    with respx.mock(assert_all_mocked=True) as mock:
        mock_automation_lookup(raw, mock)
        result = _invoke(
            "steps", "edit", raw["api_name"], "s07_update_variable", "--dry-run",
            "--spec-file", str(spec),
        )  # fmt: skip

    assert result.exit_code == 0, result.output
    warning = (
        "steps after exit_loop step 's09_exit_loop' never run: s07_update_variable"
    )
    assert warning in " ".join(result.stderr.split())


def test_steps_add_drops_a_copied_id(live, tmp_path) -> None:
    spec = tmp_path / "step.json"
    spec.write_text(json.dumps({"step_type": "stop_execution", "id": _s00_id(live)}))

    result = _invoke(
        "steps",
        "add",
        API_NAME,
        "--parent",
        "s01_code_step",
        "--yes",
        "--spec-file",
        str(spec),
    )

    assert result.exit_code == 0, result.output
    (new,) = [
        s for s in request_json(live.put)["steps"] if s["type"] == "stop_execution"
    ]
    assert "id" not in new
    assert new["parent_key"] == "s01_code_step"
    assert new["action_stop_execution"] == {"action": "stop_and_complete"}


def _add_live_stop(live: SimpleNamespace, block: dict[str, Any]) -> str:
    """Hang a stop with ``block`` off the live automation's last step and
    return the key `steps get` gives it."""
    live.raw["steps"].append(
        {
            "id": "7c1d9e40-2b6a-4f8e-9d35-5a0e6c4b1f27",
            "step_type": "stop_execution",
            "order": 2,
            "description": "Stop Execution",
            "user_description": "",
            "parent_step_id": live.raw["steps"][1]["id"],
            "parent_condition": "",
            "action_stop_execution": block,
            "action_on_failure": "notify_continue",
            "should_skip_execution": False,
            "error_notification_severity_level": "inherit",
        }
    )
    (stop,) = [
        s for s in live_to_payload(live.raw)["steps"] if s["type"] == "stop_execution"
    ]
    return stop["key"]


def _put_stop_block(live: SimpleNamespace) -> dict[str, Any]:
    (stop,) = [
        s for s in request_json(live.put)["steps"] if s["type"] == "stop_execution"
    ]
    return stop["action_stop_execution"]


def test_roundtrip_resends_a_saved_null_stop_action_as_it_is(live) -> None:
    _add_live_stop(live, {"action": None, "notify": False})

    assert roundtrip_automation(API_NAME, execute=True)["drift"] == []
    assert _put_stop_block(live) == {"notify": False}


_FAIL_NOTIFY = {"action": "stop_and_fail", "notify": True}


@pytest.mark.parametrize(
    "live_block, patch, sent",
    [
        (_FAIL_NOTIFY, {}, _FAIL_NOTIFY),
        (_FAIL_NOTIFY, {"notify": False}, {**_FAIL_NOTIFY, "notify": False}),
        (_FAIL_NOTIFY, {"action": "pause"}, {**_FAIL_NOTIFY, "action": "pause"}),
        (
            {"action": None, "notify": True},
            {},
            {"action": "stop_and_complete", "notify": True},
        ),
        (
            _FAIL_NOTIFY,
            {"action": None},
            {"action": "stop_and_complete", "notify": True},
        ),
    ],
)
def test_steps_edit_stop_keeps_the_live_action_and_notify_it_leaves_out(
    live, tmp_path, live_block, patch, sent
) -> None:
    key = _add_live_stop(live, live_block)
    spec = tmp_path / "patch.json"
    spec.write_text(json.dumps({"action_stop_execution": patch}))

    result = _invoke("steps", "edit", API_NAME, key, "--yes", "--spec-file", str(spec))

    assert result.exit_code == 0, result.output
    assert _put_stop_block(live) == sent


def test_steps_edit_without_the_stop_block_leaves_it_alone(live, tmp_path) -> None:
    key = _add_live_stop(live, {"action": None, "notify": False})
    spec = tmp_path / "patch.json"
    spec.write_text(json.dumps({"user_description": "End"}))

    result = _invoke("steps", "edit", API_NAME, key, "--yes", "--spec-file", str(spec))

    assert result.exit_code == 0, result.output
    assert _put_stop_block(live) == {"notify": False}


# ---------------------------------------------------------------------------
# kizen automations activate / deactivate / move
# ---------------------------------------------------------------------------


def test_activate_patches_active_with_the_read_revision(live) -> None:
    result = _invoke("activate", API_NAME, "--yes")

    assert result.exit_code == 0, result.output
    detail_path = f"{AUTO_PATH}/{live.raw['id']}"
    assert live.calls() == [
        *live.read,  # preview
        *live.read,  # apply
        ("PATCH", detail_path),
        ("GET", detail_path),
    ]
    assert request_json(live.patch) == {"active": True, "last_revision": 2}
    assert "done — active: False → True" in result.output


@pytest.mark.parametrize("verb, active", [("activate", True), ("deactivate", False)])
def test_activate_and_deactivate_never_build_the_automation_payload(
    monkeypatch, verb, active
) -> None:
    """A step the CLI can't translate doesn't block them: only
    `{active, last_revision}` is sent."""
    import kizen_builder.translate as translate

    def no_payload(raw):
        raise AssertionError("built the automation payload")

    monkeypatch.setattr(translate, "live_to_payload", no_payload)
    raw = load_fixture("automations/plugin_code_steps.raw.json")
    raw["active"] = not active
    raw["steps"][1]["action_plugin_code_step"]["new_setting"] = "on"
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        mock_automation_lookup(raw, mock)
        path = f"{FAKE_BASE_URL}{AUTO_PATH}/{raw['id']}"
        put = mock.put(path).respond(json=raw)
        patch = mock.patch(path).respond(json=raw)

        result = _invoke(verb, raw["api_name"], "--yes")

    assert result.exit_code == 0, result.output
    assert not put.called
    assert request_json(patch) == {
        "active": active,
        "last_revision": raw["revision"],
    }


def test_activate_dry_run_shows_the_patch_and_sends_nothing(live) -> None:
    result = _invoke("activate", API_NAME, "--dry-run")

    assert result.exit_code == 0, result.output
    assert 'PATCH {"active": true, "last_revision": 2}' in result.output
    assert not live.put.called
    assert not live.patch.called


def test_deactivate_an_inactive_automation_is_a_no_op(live) -> None:
    result = _invoke("deactivate", API_NAME, "--yes")

    assert result.exit_code == 0, result.output
    assert not live.put.called
    assert not live.patch.called


def _move_body(live: SimpleNamespace, folder: dict[str, str]) -> dict[str, Any]:
    return {
        "automation_ids": [live.raw["id"]],
        "folder_ids": [],
        "new_parent_folder_id": folder["id"],
    }


def test_move_posts_to_folders_move_without_a_put(live) -> None:
    result = _invoke("move", API_NAME, "--folder", "Intake", "--yes", "--json")

    assert result.exit_code == 0, result.output
    assert request_json(live.move) == _move_body(live, INTAKE_FOLDER)
    assert not live.put.called
    out = json.loads(result.output)
    assert (out["revision_before"], out["revision_after"]) == (2, 2)
    assert out["after"] == INTAKE_FOLDER


def test_move_prints_done_not_put(live) -> None:
    result = _invoke("move", API_NAME, "--folder", "Intake", "--yes")

    assert result.exit_code == 0, result.output
    assert "done — folder: <business_root> → Intake" in result.output
    assert "PUT" not in result.output


def test_move_without_a_folder_targets_the_business_root(live) -> None:
    # Already at the root would be a no-op. The detail GET reads live.raw on
    # each call, so this moves the served automation to Intake first.
    live.raw["folder"] = INTAKE_FOLDER

    result = _invoke("move", API_NAME, "--yes")

    assert result.exit_code == 0, result.output
    assert request_json(live.move) == _move_body(live, ROOT_FOLDER)
    assert not live.put.called


def test_move_to_the_folder_it_is_in_posts_nothing(live) -> None:
    result = _invoke("move", API_NAME, "--folder", ROOT_FOLDER["id"], "--yes")

    assert result.exit_code == 0, result.output
    assert "no-op" in result.output
    assert not live.move.called


def test_move_to_an_unknown_folder_exits_1(live) -> None:
    result = _invoke("move", API_NAME, "--folder", "Nowhere", "--yes")

    assert result.exit_code == 1, result.output
    assert "folder 'Nowhere' not found" in result.output
    assert not live.move.called
    assert not live.put.called


def test_list_refuses_a_folder_name_two_folders_share() -> None:
    twin = {**INTAKE_FOLDER, "id": "9b1d4c2e-7a8f-4e3b-8c5d-1f2a3b4c5d6e"}
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        mock.get(f"{FAKE_BASE_URL}{FOLDERS_PATH}").respond(
            json={"results": [ROOT_FOLDER, INTAKE_FOLDER, twin], "next": None}
        )
        listing = mock.get(f"{FAKE_BASE_URL}{AUTO_PATH}").respond(
            json={"results": [], "next": None}
        )
        result = _invoke("list", "--folder", "Intake")

    assert result.exit_code == 1, result.output
    assert "matches 2 folders" in result.output
    assert not listing.called


def test_steps_add_prints_a_plugin_binding_warning_once(
    live, tmp_path, monkeypatch
) -> None:
    from kizen_builder.tools.planners.automations import LiveContext

    bootstrap = load_fixture("business_apps/bootstrap.json")
    monkeypatch.setattr(LiveContext, "plugin_installs", lambda self: bootstrap)
    note = {"name": "note", "input_type": "static_value", "static_value": "hi"}
    spec = tmp_path / "step.json"
    spec.write_text(
        json.dumps(
            {
                "step_type": "plugin_code_step",
                "action_plugin_code_step": {
                    "plugin_app_api_name": "example_plugin",
                    "action_step_api_name": "convert_to_pdf",
                    "inputs": [note],
                },
            }
        )
    )

    result = _invoke(
        "steps", "add", API_NAME, "--root", "--dry-run", "--spec-file", str(spec)
    )

    assert result.exit_code == 0, result.output
    warning = (
        "plugin step 'convert_to_pdf' takes no input 'note'. Kizen saves it, but "
        "the step never receives it."
    )
    assert plain(result.output).count(warning) == 1
