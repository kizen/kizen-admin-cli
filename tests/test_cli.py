"""CLI surface tests: argument wiring, output formats, exit codes."""

from __future__ import annotations

import functools
import json
import re
import time

import httpx
import pytest
import respx
from rich.console import Console
from typer.testing import CliRunner

import kizen_builder.cli as cli
from kizen_builder.cli import init as init_cli
from kizen_builder.cli import objects as objects_cli
from kizen_builder.tools import automations as auto_tools
from kizen_builder.tools import forms as form_tools
from kizen_builder.tools import objects as obj_tools
from kizen_builder.tools import permissions as perm_tools
from kizen_builder.tools import plans as plan_tools
from kizen_builder.tools import records as record_tools
from kizen_builder.tools import service_accounts as sa_tools
from kizen_builder.tools import team as team_tools
from kizen_builder.tools.planners import automations as auto_planners
from kizen_builder.tools.planners import fields as field_planners
from kizen_builder.tools.planners import forms as form_planners
from kizen_builder.tools.planners import objects as object_planners
from kizen_builder.tools.planners import records as record_planners
from kizen_builder.translate import live_to_payload
from tests.conftest import (
    FAKE_BASE_URL,
    FAKE_BUSINESS_ID,
    FIXTURES,
    OTHER_BUSINESS_ID,
    load_fixture,
    mock_automation_lookup,
    plain,
)

runner = CliRunner()


def test_objects_list_json(monkeypatch):
    fake = [
        {
            "env": "testenv",
            "id": "abc",
            "api_name": "invoice",
            "display_name": "Invoices",
            "entity_name": "Invoice",
            "object_type": "standard",
            "deleted": False,
        }
    ]
    monkeypatch.setattr(obj_tools, "list_objects", lambda: fake)
    result = runner.invoke(cli.app, ["objects", "list", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == fake


def test_objects_list_table(monkeypatch):
    fake = [
        {
            "env": "testenv",
            "id": "abcd1234-x",
            "api_name": "invoice",
            "display_name": "Invoices",
            "entity_name": "Invoice",
            "object_type": "standard",
            "deleted": False,
        }
    ]
    monkeypatch.setattr(obj_tools, "list_objects", lambda: fake)
    result = runner.invoke(cli.app, ["objects", "list"])
    assert result.exit_code == 0
    assert "invoice" in result.stdout
    assert "Invoices" in result.stdout


def _fake_object_with_options():
    # Real object/category/field/option ids and labels from the `encounters`
    # object in the pinned `cli-testing` sandbox (see Verification) — two
    # dropdown fields with 11 options each, plus a long-api_name text field
    # and a relationship field with a long target, so the table's natural
    # width meaningfully exceeds the console's fixed 220 columns and this
    # test actually exercises the width-pressure column-collapse regression,
    # not just "does an options column exist."
    return {
        "env": "testenv",
        "id": "98649f6d-b809-4c9a-980d-8ee54708a8a6",
        "api_name": "encounters",
        "display_name": "Encounters",
        "entity_name": "Encounter",
        "object_type": "standard",
        "stages": None,
        "categories": [
            {"id": "180d7be3-e952-4d98-8efe-871004cdf350", "name": "Reason for Visit"},
            {
                "id": "1213bae3-8e98-4783-b484-7b4b03688b84",
                "name": "Encounter Type & Class",
            },
            {"id": "a97b03d9-3e9f-43bd-9efc-4fe998f941df", "name": "Hospitalization"},
            {"id": "e5f7548b-516d-44ab-a1bc-67e2b11273b0", "name": "Diagnosis Links"},
        ],
        "fields": [
            {
                "id": "9bb801d2-8a40-4934-8e29-1d33a8000fa0",
                "api_name": "clinical_notes",
                "display_name": "Clinical Notes",
                "field_type": "longtext",
                "category_id": "180d7be3-e952-4d98-8efe-871004cdf350",
                "is_required": False,
                "deleted": False,
                "relation": None,
                "relation_target": None,
                "relation_cardinality": None,
                "options": None,
            },
            {
                "id": "c1919144-ad35-45d2-87b5-b8b6b941a41b",
                "api_name": "service_type",
                "display_name": "Service Type",
                "field_type": "dropdown",
                "category_id": "1213bae3-8e98-4783-b484-7b4b03688b84",
                "is_required": False,
                "deleted": False,
                "relation": None,
                "relation_target": None,
                "relation_cardinality": None,
                "options": [
                    {
                        "id": "6c424e05-c021-4267-a1aa-21e1bb9d9780",
                        "name": "Primary Care",
                        "code": "",
                    },
                    {
                        "id": "185ce7d1-88d6-40d2-9d49-0c86af1ce99f",
                        "name": "Cardiology",
                        "code": "",
                    },
                    {
                        "id": "09ee0582-c904-47b8-ac43-edf7f29d224a",
                        "name": "Orthopedics",
                        "code": "",
                    },
                    {
                        "id": "7e8f5020-d35b-487a-b2e8-77ffbfa91823",
                        "name": "Neurology",
                        "code": "",
                    },
                    {
                        "id": "ce58a00b-7fd4-4863-b1e0-7e446bbff332",
                        "name": "Oncology",
                        "code": "",
                    },
                    {
                        "id": "b0c63ec2-7b46-4d9f-be9a-e0e25dac1072",
                        "name": "Behavioral Health",
                        "code": "",
                    },
                    {
                        "id": "b1cf9d6a-db75-462f-9ced-247277ee9aae",
                        "name": "OB/GYN",
                        "code": "",
                    },
                    {
                        "id": "f29ed578-3e2b-40ce-abf4-015a12af71b8",
                        "name": "Pediatrics",
                        "code": "",
                    },
                    {
                        "id": "a0f239a9-3bf0-4ce4-ae22-7505e7ee3d18",
                        "name": "Radiology",
                        "code": "",
                    },
                    {
                        "id": "a7fab285-15b7-4882-b20c-3d708d9b3c0e",
                        "name": "Laboratory",
                        "code": "",
                    },
                    {
                        "id": "5d92c5db-f75a-4979-a1c4-359b2219c9ad",
                        "name": "Other",
                        "code": "",
                    },
                ],
            },
            {
                "id": "c7df5b14-7bfb-4976-90ae-ef6f1486a8f6",
                "api_name": "discharge_disposition",
                "display_name": "Discharge Disposition",
                "field_type": "dropdown",
                "category_id": "a97b03d9-3e9f-43bd-9efc-4fe998f941df",
                "is_required": False,
                "deleted": False,
                "relation": None,
                "relation_target": None,
                "relation_cardinality": None,
                "options": [
                    {
                        "id": "d1e158c6-cec3-4ce1-b149-151b792b816c",
                        "name": "Home / Self Care",
                        "code": "",
                    },
                    {
                        "id": "2e4e5cf8-5825-4ac6-bb75-c5b89336302c",
                        "name": "Home with Home Health",
                        "code": "",
                    },
                    {
                        "id": "f9be7a9a-e1a8-4f5b-b879-8d7048867c72",
                        "name": "Skilled Nursing Facility",
                        "code": "",
                    },
                    {
                        "id": "58314125-fcbf-41c4-ab16-56d762a0e382",
                        "name": "Inpatient Rehab",
                        "code": "",
                    },
                    {
                        "id": "37049eb5-d99f-4264-9603-e558f88f3ebb",
                        "name": "Long-Term Care",
                        "code": "",
                    },
                    {
                        "id": "4ffe7165-9cea-4412-90dc-a7b3abb6c5f7",
                        "name": "Transferred to Another Hospital",
                        "code": "",
                    },
                    {
                        "id": "06474da6-5c75-4c0e-8368-62d42bdc9c32",
                        "name": "Hospice - Home",
                        "code": "",
                    },
                    {
                        "id": "19d35c5f-83cf-4eb4-a19c-06d017b0ec02",
                        "name": "Hospice - Facility",
                        "code": "",
                    },
                    {
                        "id": "d522ecd7-d1d9-498d-9a3f-126be7ac0cd6",
                        "name": "Left Against Medical Advice",
                        "code": "",
                    },
                    {
                        "id": "0e1271dd-169c-4b19-91fc-7126828ac2fc",
                        "name": "Expired",
                        "code": "",
                    },
                    {
                        "id": "d24e5b5e-4e3e-4861-b64d-0d620ddd6b0e",
                        "name": "Other",
                        "code": "",
                    },
                ],
            },
            {
                "id": "0a7fc18c-211f-4b48-9265-34b502b73070",
                "api_name": "primary_diagnosis_description",
                "display_name": "Primary Diagnosis Description",
                "field_type": "text",
                "category_id": "e5f7548b-516d-44ab-a1bc-67e2b11273b0",
                "is_required": False,
                "deleted": False,
                "relation": None,
                "relation_target": None,
                "relation_cardinality": None,
                "options": None,
            },
            {
                "id": "ae78e103-ab10-47d5-9dbc-730c26ae4882",
                "api_name": "conditions",
                "display_name": "Conditions",
                "field_type": "relationship",
                "category_id": "1213bae3-8e98-4783-b484-7b4b03688b84",
                "is_required": False,
                "deleted": False,
                "relation": "many_to_many",
                "relation_target": "conditions",
                "relation_cardinality": "many_to_many",
                "options": None,
            },
        ],
    }


def test_objects_get_table_shows_full_option_uuids(monkeypatch):
    fake = _fake_object_with_options()
    monkeypatch.setattr(obj_tools, "get_object", lambda api_name: fake)
    result = runner.invoke(cli.app, ["objects", "get", "encounters"])
    assert result.exit_code == 0
    assert "6c424e05-c021-4267-a1aa-21e1bb9d9780" in result.stdout
    assert "185ce7d1-88d6-40d2-9d49-0c86af1ce99f" in result.stdout
    assert "4ffe7165-9cea-4412-90dc-a7b3abb6c5f7" in result.stdout
    assert "Primary Care" in result.stdout
    assert "Transferred to Another Hospital" in result.stdout
    assert "…" not in result.stdout


def test_objects_get_csv_shows_full_option_uuids(monkeypatch):
    fake = _fake_object_with_options()
    monkeypatch.setattr(obj_tools, "get_object", lambda api_name: fake)
    result = runner.invoke(cli.app, ["objects", "get", "encounters", "--output", "csv"])
    assert result.exit_code == 0
    assert "6c424e05-c021-4267-a1aa-21e1bb9d9780" in result.stdout
    assert "4ffe7165-9cea-4412-90dc-a7b3abb6c5f7" in result.stdout
    assert "Primary Care" in result.stdout


def test_objects_get_json_options_unchanged(monkeypatch):
    monkeypatch.setenv("KIZEN_OUTPUT", "terminal")
    fake = _fake_object_with_options()
    monkeypatch.setattr(obj_tools, "get_object", lambda api_name: fake)
    result = runner.invoke(cli.app, ["objects", "get", "encounters", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["fields"][1]["options"] == fake["fields"][1]["options"]
    assert data["fields"][2]["options"] == fake["fields"][2]["options"]


def test_objects_get_table_survives_narrower_console(monkeypatch):
    # The shared console is fixed at width=220 in production, but Rich's
    # column-collapse algorithm only stops shrinking a column once it's
    # *narrower* than the console — a table that just barely fits at 220
    # gives no evidence the no_wrap protection is doing anything. Forcing a
    # narrower console is how you tell "protected" apart from "happened not
    # to need it": at width=150 the naive rendering this item replaced
    # (no `no_wrap`, no `crop=False`) ellipsis-truncates every UUID in this
    # fixture, while the current rendering does not.
    fake = _fake_object_with_options()
    monkeypatch.setattr(obj_tools, "get_object", lambda api_name: fake)
    monkeypatch.setattr(objects_cli, "console", Console(width=150, color_system=None))
    result = runner.invoke(cli.app, ["objects", "get", "encounters"])
    assert result.exit_code == 0
    assert "6c424e05-c021-4267-a1aa-21e1bb9d9780" in result.stdout
    assert "4ffe7165-9cea-4412-90dc-a7b3abb6c5f7" in result.stdout
    assert "…" not in result.stdout


def test_records_list_forwards_search_and_limit(monkeypatch):
    seen = {}

    def fake_search(object_api_name, filters=None, search=None, limit=100):
        seen.update(object_api_name=object_api_name, search=search, limit=limit)
        return []

    monkeypatch.setattr(record_tools, "search_records", fake_search)
    result = runner.invoke(
        cli.app, ["records", "list", "tax_lot", "--search", "main", "-n", "7"]
    )
    assert result.exit_code == 0
    assert seen == {"object_api_name": "tax_lot", "search": "main", "limit": 7}


def test_automations_get_raw_emits_full_response(monkeypatch):
    raw = load_fixture("automations/two_code_steps.raw.json")
    monkeypatch.setattr(
        auto_tools,
        "get_automation",
        lambda api_name: {"api_name": api_name, "raw": raw},
    )
    result = runner.invoke(
        cli.app, ["automations", "get", "test_two_code_steps", "--raw"]
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout) == raw


def test_automations_get_shows_webhook_auth_type():
    """Webhook rows carry their auth type; other trigger rows don't get the key."""
    raw = load_fixture("automations/webhook_auth_triggers.raw.json")
    with respx.mock:
        mock_automation_lookup(raw)
        rows = auto_tools.get_automation(raw["api_name"])["triggers"]
        result = runner.invoke(cli.app, ["automations", "get", raw["api_name"]])
    assert [r.get("auth_type") for r in rows] == [
        None,
        "kizen_api",
        "http_header",
        "basic_auth",
        "none",
    ]
    assert "auth_type" not in rows[0]
    assert result.exit_code == 0, result.output
    assert "auth" in result.stdout and "basic_auth" in result.stdout


def _get_branching(*args):
    raw = load_fixture("automations/branching_test.raw.json")
    with respx.mock:
        mock_automation_lookup(raw)
        result = runner.invoke(cli.app, ["automations", "get", raw["api_name"], *args])
    assert result.exit_code == 0, result.output
    return raw, result


def test_automations_get_json_shows_concurrency_settings():
    raw = load_fixture("automations/branching_test.raw.json")
    raw.update(
        trigger_throttle_seconds=0.0,
        concurrency_limit="only_one_active_per_record",
        concurrent_execution_behavior="queue",
    )
    with respx.mock:
        mock_automation_lookup(raw)
        result = runner.invoke(
            cli.app, ["automations", "get", raw["api_name"], "--json"]
        )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    keys = list(data)
    assert keys[keys.index("priority_rank") + 1 : keys.index("variables")] == [
        "trigger_throttle_seconds",
        "concurrency_limit",
        "concurrent_execution_behavior",
    ]
    assert (data["concurrency_limit"], data["concurrent_execution_behavior"]) == (
        "only_one_active_per_record",
        "queue",
    )


def test_automations_get_json_shows_the_return_settings():
    raw = load_fixture("automations/return_values.raw.json")
    with respx.mock:
        mock_automation_lookup(raw)
        result = runner.invoke(
            cli.app, ["automations", "get", raw["api_name"], "--json"]
        )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    keys = list(data)
    assert keys[keys.index("priority_rank") + 1 : keys.index("variables")] == [
        "trigger_throttle_seconds",
        "concurrency_limit",
        "repeated_return_behavior",
        "is_callable",
    ]
    assert data["repeated_return_behavior"] == "fail"
    assert data["is_callable"] is True
    assert [v["name"] for v in data["variables"] if v["is_return_variable"]] == [
        "out_msg",
        "out_date",
    ]


def test_automations_get_leads_step_rows_with_the_step_key():
    raw, result = _get_branching()
    step_ids = [s["id"] for s in raw["steps"]]
    assert (
        "s02_branch" in result.stdout and "s18_create_related_entity" in result.stdout
    )
    assert not any(i[:8] in result.stdout for i in step_ids)
    assert raw["id"] in result.stdout


def test_automations_get_json_carries_each_steps_config_block():
    raw, result = _get_branching("--json")
    data = json.loads(result.stdout)
    assert list(data) == [
        "api_name",
        "name",
        "id",
        "revision",
        "active",
        "type",
        "target_object",
        "user_description",
        "skip_non_working_days",
        "priority_rank",
        "trigger_throttle_seconds",
        "variables",
        "outline",
        "triggers",
        "steps",
    ]
    assert data["id"] == raw["id"]
    assert data["type"] == raw["type"]
    payload = live_to_payload(raw)
    assert data["variables"] == payload["variables"]
    assert [s["key"] for s in data["outline"]["steps"]] == [
        s["key"] for s in payload["steps"]
    ]
    assert all(list(s)[0] == "key" and "prefix" not in s for s in data["steps"])
    assert all("key" not in t for t in data["triggers"])
    (trigger,) = data["triggers"]
    assert trigger["trigger_manual"] == payload["triggers"][0]["trigger_manual"]
    s12 = next(s for s in data["steps"] if s["key"] == "s12_search_records")
    assert s12["action_search_records"] == next(
        s["action_search_records"]
        for s in payload["steps"]
        if s["key"] == "s12_search_records"
    )


@pytest.mark.parametrize(
    "path",
    sorted((FIXTURES / "automations").glob("*.raw.json")),
    ids=lambda p: p.name.split(".")[0],
)
def test_automations_get_json_fits_the_agent_cap_with_the_outline_first(path):
    """The in-app agent cuts a command's output at 20,000 characters: the
    whole read must fit, outline included, with the outline before any config
    block."""
    raw = json.loads(path.read_text())
    with respx.mock:
        mock_automation_lookup(raw)
        result = runner.invoke(
            cli.app, ["automations", "get", raw["api_name"], "--json"]
        )
    assert result.exit_code == 0, result.output
    assert len(result.stdout) < 20_000
    assert list(json.loads(result.stdout))[-3:] == ["outline", "triggers", "steps"]


def _long_string(step: dict) -> tuple[str, str, str] | None:
    """The first config field in ``step`` holding a string over 2,000 chars."""
    for block, value in step.items():
        if isinstance(value, dict):
            for field, inner in value.items():
                if isinstance(inner, str) and len(inner) > 2000:
                    return block, field, inner
    return None


def test_automations_get_json_elides_long_strings_that_steps_get_prints_whole():
    raw = load_fixture("automations/llm_comparison.raw.json")
    step, (block, field, text) = next(
        (s, found) for s in live_to_payload(raw)["steps"] if (found := _long_string(s))
    )
    with respx.mock:
        mock_automation_lookup(raw)
        got = runner.invoke(cli.app, ["automations", "get", raw["api_name"], "--json"])
        one = runner.invoke(
            cli.app, ["automations", "steps", "get", raw["api_name"], step["key"]]
        )
    elided = next(s for s in json.loads(got.stdout)["steps"] if s["key"] == step["key"])
    assert elided[block][field] == (
        f"<{len(text):,} chars elided; "
        f"kizen automations steps get {raw['api_name']} {step['key']}>"
    )
    assert json.loads(one.stdout)[block][field] == text


def test_automations_get_json_over_the_cap_keeps_every_key_and_points_at_the_rest():
    """A read too big for the cap cuts config blocks, then whole steps, to a
    stand-in naming the `steps get` that prints them; the outline keeps every
    step."""
    raw = load_fixture("automations/on_or_around_date_goto.raw.json")
    keys = [s["key"] for s in live_to_payload(raw)["steps"]]
    with respx.mock:
        mock_automation_lookup(raw)
        got = json.loads(
            runner.invoke(
                cli.app, ["automations", "get", raw["api_name"], "--json"]
            ).stdout
        )
    assert [s["key"] for s in got["outline"]["steps"]] == keys
    assert [s["key"] for s in got["steps"]] == keys
    cut = 0
    for step in got["steps"]:
        for value in step.values():
            if isinstance(value, str) and value.endswith(
                " chars elided; "
                f"kizen automations steps get {raw['api_name']} {step['key']}>"
            ):
                cut += 1
    assert cut


def _untranslatable(monkeypatch):
    import kizen_builder.translate as translate

    def broken(raw):
        raise KeyError("step_new_kind")

    monkeypatch.setattr(translate, "live_to_payload", broken)
    return load_fixture("automations/two_code_steps.raw.json")


def test_automations_get_falls_back_to_the_summary_when_translation_fails(
    monkeypatch,
):
    """`get` is the first read before any change, so a translator gap warns
    and prints the summary instead of failing."""
    raw = _untranslatable(monkeypatch)
    with respx.mock:
        mock_automation_lookup(raw)
        result = runner.invoke(
            cli.app, ["automations", "get", raw["api_name"], "--json"]
        )
    assert result.exit_code == 0, result.output
    assert "couldn't translate this automation ('step_new_kind')" in plain(
        result.stderr
    )
    got = json.loads(result.stdout)
    assert got["api_name"] == raw["api_name"]
    assert [s["id"] for s in got["steps"]] == [
        s["id"] for s in sorted(raw["steps"], key=lambda s: s["order"])
    ]


def test_automations_steps_get_reports_a_failed_translation(monkeypatch):
    raw = _untranslatable(monkeypatch)
    with respx.mock:
        mock_automation_lookup(raw)
        result = runner.invoke(
            cli.app, ["automations", "steps", "get", raw["api_name"], "s00_code_step"]
        )
    assert result.exit_code == 1
    assert "step_new_kind" in plain(result.stderr)


@pytest.mark.parametrize("verb", ["create", "update"])
def test_automation_spec_with_a_get_json_stand_in_fails_the_dry_run(verb):
    marker = "<4,812 chars elided; kizen automations steps get x s00_code_step>"
    spec = {
        "name": "X",
        "api_name": "x",
        "type": "global",
        "steps": [
            {
                "key": "s00_code_step",
                "step_type": "code_step",
                "order": 0,
                "action_code_step": {"script": marker, "inputs": [], "outputs": []},
            }
        ],
    }

    result = runner.invoke(
        cli.app, ["automations", verb, "--dry-run"], input=json.dumps(spec)
    )

    assert result.exit_code == 1, result.output
    assert (
        "step 's00_code_step' action_code_step.script: this is the stand-in "
        "`automations get --json` prints for a long value; fetch the full value "
        "with `kizen automations steps get x s00_code_step`"
    ) in plain(result.stderr)


def test_records_list_csv_flattens_fields(monkeypatch):
    records = load_fixture("records/list_tax_lot.json")
    monkeypatch.setattr(record_tools, "search_records", lambda *a, **k: records)
    result = runner.invoke(cli.app, ["records", "list", "tax_lot", "-o", "csv"])
    assert result.exit_code == 0
    lines = result.stdout.strip().splitlines()
    header = lines[0].split(",")
    assert header[0] == "id"
    assert "ticker_symbol" in header  # a field was flattened into a column
    assert len(lines) == 1 + len(records)  # header + one row per record


def test_json_flag_and_output_json_are_equivalent(monkeypatch):
    monkeypatch.setenv("KIZEN_OUTPUT", "terminal")
    records = load_fixture("records/list_tax_lot.json")
    monkeypatch.setattr(record_tools, "search_records", lambda *a, **k: records)
    a = runner.invoke(cli.app, ["records", "list", "tax_lot", "--json"])
    b = runner.invoke(cli.app, ["records", "list", "tax_lot", "-o", "json"])
    assert a.exit_code == b.exit_code == 0
    assert json.loads(a.stdout) == json.loads(b.stdout) == records


def test_records_list_forwards_fields(monkeypatch):
    seen = {}

    def fake_search(
        object_api_name, filters=None, search=None, limit=100, field_names=None
    ):
        seen.update(field_names=field_names)
        return []

    monkeypatch.setattr(record_tools, "search_records", fake_search)
    result = runner.invoke(
        cli.app,
        ["records", "list", "tax_lot", "--fields", "ticker_symbol,purchase_price"],
    )
    assert result.exit_code == 0
    assert seen["field_names"] == ["ticker_symbol", "purchase_price"]


def test_records_list_table_shows_requested_field_columns(monkeypatch):
    records = load_fixture("records/list_tax_lot.json")
    monkeypatch.setattr(record_tools, "search_records", lambda *a, **k: records)
    result = runner.invoke(
        cli.app, ["records", "list", "tax_lot", "--fields", "ticker_symbol"]
    )
    assert result.exit_code == 0
    assert "ticker_symbol" in result.stdout
    assert "VTI" in result.stdout  # the fixture's ticker_symbol value


def test_records_list_unknown_field_rejected_before_table(monkeypatch):
    def fake_search(
        object_api_name, filters=None, search=None, limit=100, field_names=None
    ):
        raise LookupError(
            f"field 'bogus_field' not found on '{object_api_name}'. "
            "Available: ['name', 'ticker_symbol']"
        )

    monkeypatch.setattr(record_tools, "search_records", fake_search)
    result = runner.invoke(
        cli.app, ["records", "list", "tax_lot", "--fields", "bogus_field"]
    )
    assert result.exit_code == 1
    assert "bogus_field" in result.stderr
    assert "Available" in result.stderr
    assert "record(s)" not in result.stdout  # no table rendered on validation failure


# Shaped like the tools layer's own output once field_names has narrowed the
# server's response: only the requested field plus the auto-added `name`,
# never the object's other fields.
_FIELD_SCOPED_RECORDS = [
    {
        "id": "r1",
        "fields": {
            "u1": {"name": "ticker_symbol", "value": "VTI"},
            "u2": {"name": "name", "value": "Lot A"},
        },
    }
]


def test_records_list_csv_shows_id_name_and_requested_fields(monkeypatch):
    monkeypatch.setattr(
        record_tools, "search_records", lambda *a, **k: _FIELD_SCOPED_RECORDS
    )
    result = runner.invoke(
        cli.app,
        ["records", "list", "tax_lot", "--fields", "ticker_symbol", "-o", "csv"],
    )
    assert result.exit_code == 0
    header = result.stdout.strip().splitlines()[0].split(",")
    assert header == ["id", "ticker_symbol", "name"]


def test_records_list_json_shows_id_name_and_requested_fields(monkeypatch):
    monkeypatch.setattr(
        record_tools, "search_records", lambda *a, **k: _FIELD_SCOPED_RECORDS
    )
    result = runner.invoke(
        cli.app, ["records", "list", "tax_lot", "--fields", "ticker_symbol", "--json"]
    )
    assert result.exit_code == 0
    field_names = {f["name"] for f in json.loads(result.stdout)[0]["fields"].values()}
    assert field_names == {"ticker_symbol", "name"}


def test_invalid_output_format_is_usage_error(monkeypatch):
    monkeypatch.setattr(obj_tools, "list_objects", lambda: [])
    result = runner.invoke(cli.app, ["objects", "list", "-o", "yaml"])
    assert result.exit_code == 2


def test_runs_list_csv_uses_untruncated_ids(monkeypatch):
    execs = load_fixture("executions/list_record_test.json")
    monkeypatch.setattr(auto_tools, "list_executions", lambda *a, **k: execs)
    result = runner.invoke(
        cli.app, ["automations", "runs", "list", "record_test", "-o", "csv"]
    )
    assert result.exit_code == 0
    # Full execution_id present (table view truncates to 8 chars + ellipsis).
    assert execs[0]["execution_id"] in result.stdout


def test_runs_list_negative_limit_is_usage_error(monkeypatch):
    calls = []
    monkeypatch.setattr(
        auto_tools, "list_executions", lambda *a, **k: calls.append(k) or []
    )
    result = runner.invoke(
        cli.app, ["automations", "runs", "list", "record_test", "-n", "-1"]
    )
    assert result.exit_code == 2
    assert calls == []


@pytest.mark.parametrize(
    ("argv", "expected"),
    [(["-n", "0"], None), ([], 25), (["-n", "150"], 150)],
)
def test_runs_list_limit_reaches_the_tool(monkeypatch, argv, expected):
    captured = {}

    def fake(api_name, *, limit):
        captured["limit"] = limit
        return []

    monkeypatch.setattr(auto_tools, "list_executions", fake)
    result = runner.invoke(
        cli.app, ["automations", "runs", "list", "record_test", *argv, "--json"]
    )
    assert result.exit_code == 0, result.output
    assert captured["limit"] == expected


# The commands that share `limit_option` with `runs list`: the tool module and
# function each one calls, its argv up to the flags, and its default `-n`.
_LIMIT_COMMANDS = {
    "records list": (
        record_tools,
        "search_records",
        ["records", "list", "tax_lot"],
        100,
    ),
    "team search": (team_tools, "search_team", ["team", "search", "ann"], 10),
    "service-accounts history": (
        sa_tools,
        "list_service_account_history",
        ["service-accounts", "history", "example_bot"],
        25,
    ),
}


@pytest.mark.parametrize("command", list(_LIMIT_COMMANDS))
def test_negative_limit_is_usage_error(monkeypatch, command):
    module, func, argv, _ = _LIMIT_COMMANDS[command]
    calls = []
    monkeypatch.setattr(module, func, lambda *a, **k: calls.append(k) or [])
    result = runner.invoke(cli.app, [*argv, "-n", "-1"])
    assert result.exit_code == 2
    assert calls == []


@pytest.mark.parametrize(
    ("command", "flag", "expected"),
    [
        (command, flag, expected)
        for command, (*_, default) in _LIMIT_COMMANDS.items()
        for flag, expected in (
            (["-n", "0"], None),
            ([], default),
            (["-n", "150"], 150),
        )
    ],
)
def test_limit_reaches_the_tool(monkeypatch, command, flag, expected):
    module, func, argv, _ = _LIMIT_COMMANDS[command]
    captured = {}

    def fake(*args, **kwargs):
        captured["limit"] = kwargs["limit"]
        return []

    monkeypatch.setattr(module, func, fake)
    result = runner.invoke(cli.app, [*argv, *flag, "--json"])
    assert result.exit_code == 0, result.output
    assert captured["limit"] == expected


@pytest.mark.parametrize(
    ("argv", "noun", "default"),
    [
        (["automations", "runs", "list"], "runs", 25),
        (["records", "list"], "records", 100),
        (["team", "search"], "results", 10),
        (["service-accounts", "history"], "events", 25),
    ],
)
def test_limit_help_says_zero_means_all(argv, noun, default):
    result = runner.invoke(cli.app, [*argv, "--help"])
    assert result.exit_code == 0, result.output
    help_text = " ".join(plain(result.stdout).split())
    assert f"Max {noun} to return (0 for all)." in help_text
    assert f"[default: {default}]" in help_text


def test_retired_run_verbs_are_gone(monkeypatch):
    """The old execution(s) verbs and the show/history split no longer exist —
    runs are `list` + `view` now."""
    monkeypatch.setattr(auto_tools, "list_executions", lambda *a, **k: [])
    for argv in (
        ["automations", "executions", "record_test"],
        ["automations", "runs", "show", "x"],
        ["automations", "runs", "history", "x"],
    ):
        assert runner.invoke(cli.app, argv).exit_code != 0


def test_start_var_flags_reach_the_tool(monkeypatch):
    """--vars-json merges with repeatable --var (--var wins on conflict)."""
    captured = {}

    def fake_start(api_name, record_id, *, variables=None):
        captured["variables"] = variables
        return {
            "execution_id": "e1",
            "record_id": record_id,
            "client_id": None,
            "variable_overrides": [],
            "raw": {},
        }

    monkeypatch.setattr(auto_tools, "start_automation", fake_start)
    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--vars-json",
            '{"a": 1, "b": "x"}',
            "--var",
            "b=override",
            "--var",
            "c=3",
        ],
    )
    assert result.exit_code == 0
    assert captured["variables"] == {"a": 1, "b": "override", "c": "3"}


def test_start_rejects_malformed_var(monkeypatch):
    monkeypatch.setattr(auto_tools, "start_automation", lambda *a, **k: {})
    result = runner.invoke(
        cli.app,
        ["automations", "start", "--yes", "flow", "-r", "rec-1", "--var", "novalue"],
    )
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# `start --wait [--show-logs]` (BCLI-021) — composes BCLI-012's
# wait_for_execution()/get_execution_history(); tests mock the tool layer
# (test_start_var_flags_reach_the_tool's own pattern) for the composition
# itself, and respx + a fake clock (test_runs.py's wait_for_execution
# pattern) for the streaming behaviour that only shows up across real polls.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_return_values(monkeypatch):
    """`start --wait` reads what the run returned; these runs return nothing
    unless a test says otherwise."""
    monkeypatch.setattr(auto_tools, "get_execution_return_values", lambda _id: None)


_START_RESULT = {
    "execution_id": "e0000000-0000-4000-8000-000000000099",
    "record_id": "rec-1",
    "client_id": None,
    "variable_overrides": [],
    "raw": {},
}


def _wait_raw(execution_id, status):
    """A minimal raw GET .../automation-execution/{id} response."""
    return {
        "id": execution_id,
        "status": status,
        "automation": {"api_name": "flow"},
        "record": {"id": "rec-1"},
        "created": "2026-08-13T00:00:00Z",
        "updated": "2026-08-13T00:00:00Z",
    }


def test_start_wait_composes_start_and_wait_in_order(monkeypatch):
    """`start --wait` calls start_automation() then wait_for_execution(),
    in that order, with the first call's execution_id flowing into the
    second — the tool-composition contract, not the HTTP wire."""
    calls = []

    def fake_start(api_name, record_id, *, client_id=None, variables=None):
        calls.append(("start", api_name, record_id))
        return dict(_START_RESULT)

    def fake_wait(execution_id, *, timeout, poll_interval, on_poll=None):
        calls.append(("wait", execution_id))
        return {
            "execution_id": execution_id,
            "status": "completed",
            "timed_out": False,
            "polls": 1,
        }

    monkeypatch.setattr(auto_tools, "start_automation", fake_start)
    monkeypatch.setattr(auto_tools, "wait_for_execution", fake_wait)

    result = runner.invoke(
        cli.app, ["automations", "start", "--yes", "flow", "-r", "rec-1", "--wait"]
    )

    assert result.exit_code == 0
    assert calls == [
        ("start", "flow", "rec-1"),
        ("wait", _START_RESULT["execution_id"]),
    ]


@pytest.mark.parametrize("json_out", [False, True])
def test_start_wait_prints_what_the_run_returned(monkeypatch, json_out):
    returned = {
        "out_msg": {"data_type": "string", "raw_value": "hi", "display_value": "hi"},
        "out_date": {
            "data_type": "date",
            "raw_value": "2026-01-02",
            "display_value": "01/02/2026",
        },
    }
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {"status": "completed", "timed_out": False, "polls": 1},
    )
    monkeypatch.setattr(auto_tools, "get_execution_return_values", lambda _id: returned)
    args = ["automations", "start", "--yes", "flow", "-r", "rec-1", "--wait"]

    result = runner.invoke(cli.app, [*args, "--json"] if json_out else args)

    assert result.exit_code == 0
    if json_out:
        assert json.loads(result.stdout)["return_values"] == returned
    else:
        assert "returned: out_msg=hi, out_date=01/02/2026" in plain(result.stdout)


def test_start_wait_prints_no_returned_line_for_a_run_that_returns_nothing(
    monkeypatch,
):
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {"status": "completed", "timed_out": False, "polls": 1},
    )
    result = runner.invoke(
        cli.app, ["automations", "start", "--yes", "flow", "-r", "rec-1", "--wait"]
    )
    assert result.exit_code == 0
    assert "returned:" not in result.stdout


def test_start_without_wait_never_calls_wait_for_execution(monkeypatch):
    """Without --wait, exactly one call to start_automation() and none to
    wait_for_execution() — the byte-for-byte-unchanged requirement."""
    calls = []
    monkeypatch.setattr(
        auto_tools,
        "start_automation",
        lambda *a, **k: calls.append(1) or dict(_START_RESULT),
    )

    def boom(*a, **k):
        raise AssertionError("wait_for_execution must not run without --wait")

    monkeypatch.setattr(auto_tools, "wait_for_execution", boom)

    result = runner.invoke(
        cli.app, ["automations", "start", "--yes", "flow", "-r", "rec-1"]
    )

    assert result.exit_code == 0
    assert len(calls) == 1


@respx.mock
def test_start_wait_streams_new_history_rows_once(monkeypatch):
    """A history row prints exactly once, the poll it first appears on — not
    once per poll, and not again on a later poll that re-fetches it."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    exec_id = _START_RESULT["execution_id"]
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    exec_base = f"{FAKE_BASE_URL}/api/automation2/automation-execution"
    respx.get(f"{exec_base}/{exec_id}").mock(
        side_effect=[
            httpx.Response(200, json=_wait_raw(exec_id, "active")),
            httpx.Response(200, json=_wait_raw(exec_id, "active")),
            httpx.Response(200, json=_wait_raw(exec_id, "completed")),
        ]
    )
    trigger_row = {
        "id": "row-1",
        "trigger": {"type": "manual", "description": "Manual", "deleted": False},
        "step": None,
        "status": "completed",
        "execution_time_ms": 5,
        "created": "2026-08-13T00:00:00Z",
        "updated": "2026-08-13T00:00:00Z",
        "error": None,
        "error_description": None,
        "detailed_log": None,
    }
    respx.get(f"{exec_base}/{exec_id}/history").mock(
        side_effect=[
            httpx.Response(200, json=[]),
            httpx.Response(200, json=[trigger_row]),
            httpx.Response(200, json=[trigger_row]),
        ]
    )

    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--wait",
            "--poll-interval",
            "1",
        ],
    )

    assert result.exit_code == 0
    assert result.stdout.count("Manual") == 1
    assert "Manual [completed]" in result.stdout


@respx.mock
def test_start_wait_heartbeats_during_a_gap_with_no_new_rows(monkeypatch):
    """No new history row across several polls, but the fixed heartbeat
    interval has elapsed: a heartbeat line prints (not a step line)."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    exec_id = _START_RESULT["execution_id"]
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    exec_base = f"{FAKE_BASE_URL}/api/automation2/automation-execution"
    respx.get(f"{exec_base}/{exec_id}").mock(
        side_effect=[
            httpx.Response(200, json=_wait_raw(exec_id, "active")),
            httpx.Response(200, json=_wait_raw(exec_id, "active")),
            httpx.Response(200, json=_wait_raw(exec_id, "completed")),
        ]
    )
    respx.get(f"{exec_base}/{exec_id}/history").mock(
        return_value=httpx.Response(200, json=[])
    )
    # A fake clock that advances 20s on every read. _RunStream reads
    # time.monotonic() once (no new rows) or more (a heartbeat fires) per
    # poll; wait_for_execution itself never reads it here (--timeout 0
    # disables the deadline check that would otherwise call it too).
    clock = {"t": 0.0}

    def fake_monotonic():
        clock["t"] += 20.0
        return clock["t"]

    monkeypatch.setattr(time, "monotonic", fake_monotonic)

    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--wait",
            "--timeout",
            "0",
            "--poll-interval",
            "1",
        ],
    )

    assert result.exit_code == 0
    assert "still active" in result.stdout
    assert "poll 2" in result.stdout


_QUEUED_LINE = (
    "queued — waiting for an earlier run of this automation to finish "
    "(concurrency limit)."
)
_CANCELLED_LINE = (
    "cancelled — another run of this automation is already active "
    "(concurrency limit: cancel), so this one didn't run."
)


def _start_answering(status):
    return {**_START_RESULT, "raw": {"execution": {"id": "x", "status": status}}}


@pytest.mark.parametrize(
    "status, line",
    [("blocked", _QUEUED_LINE), ("cancelled", _CANCELLED_LINE), ("active", None)],
)
def test_start_says_why_a_concurrency_limit_held_the_run(monkeypatch, status, line):
    """Kizen answers the start with the run already `blocked` (queue) or
    `cancelled` (cancel), confirmed live 2026-12-08."""
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: _start_answering(status)
    )
    result = runner.invoke(
        cli.app, ["automations", "start", "--yes", "flow", "-r", "r"]
    )
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[0].startswith("started  execution_id=")
    notes = [ln for ln in lines if "concurrency limit" in ln]
    assert notes == ([line] if line else [])


def test_start_tolerates_execution_as_a_bare_id(monkeypatch):
    monkeypatch.setattr(
        auto_tools,
        "start_automation",
        lambda *a, **k: {**_START_RESULT, "raw": {"execution": "x"}},
    )
    result = runner.invoke(
        cli.app, ["automations", "start", "--yes", "flow", "-r", "r"]
    )
    assert result.exit_code == 0, result.output
    assert "concurrency limit" not in result.stdout


@pytest.mark.parametrize(
    "start_status, final_status, timed_out, notes, exit_code",
    [
        ("blocked", "blocked", True, [_QUEUED_LINE], 3),
        ("blocked", "completed", False, [], 0),
        ("cancelled", "cancelled", False, [_CANCELLED_LINE], 1),
        ("active", "cancelled", False, [], 1),
    ],
)
def test_start_wait_says_why_only_while_the_run_is_where_the_start_left_it(
    monkeypatch, start_status, final_status, timed_out, notes, exit_code
):
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: _start_answering(start_status)
    )
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {"status": final_status, "timed_out": timed_out, "polls": 4},
    )
    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "r",
            "--wait",
            "--timeout",
            "20",
        ],
    )
    assert result.exit_code == exit_code
    lines = result.stdout.splitlines()
    assert [ln for ln in lines if ln.startswith(("queued", "cancelled"))] == notes
    waiting = [ln for ln in lines if ln.startswith("still waiting")]
    assert len(waiting) == (1 if timed_out else 0)
    if timed_out:
        assert waiting[0].startswith(
            "still waiting for an earlier run of this automation to finish "
            "(concurrency limit: queue) after 20s — this is not a failure. "
            "Re-check with `kizen automations runs view "
        )


@respx.mock
def test_start_wait_heartbeat_says_a_blocked_run_is_waiting(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    exec_id = _START_RESULT["execution_id"]
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: _start_answering("blocked")
    )
    exec_base = f"{FAKE_BASE_URL}/api/automation2/automation-execution"
    respx.get(f"{exec_base}/{exec_id}").mock(
        side_effect=[
            httpx.Response(200, json=_wait_raw(exec_id, "blocked")),
            httpx.Response(200, json=_wait_raw(exec_id, "blocked")),
            httpx.Response(200, json=_wait_raw(exec_id, "completed")),
        ]
    )
    respx.get(f"{exec_base}/{exec_id}/history").mock(
        return_value=httpx.Response(200, json=[])
    )
    clock = {"t": 0.0}

    def fake_monotonic():
        clock["t"] += 20.0
        return clock["t"]

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--wait",
            "--timeout",
            "0",
            "--poll-interval",
            "1",
        ],
    )
    assert result.exit_code == 0
    assert "…waiting for an earlier run — " in result.stdout
    assert "still blocked" not in result.stdout


@respx.mock
def test_start_wait_without_show_logs_never_prints_detailed_log(monkeypatch):
    """--wait without --show-logs streams the step-status line but never a
    detailed_log body, even when a row carries one."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    exec_id = _START_RESULT["execution_id"]
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    exec_base = f"{FAKE_BASE_URL}/api/automation2/automation-execution"
    respx.get(f"{exec_base}/{exec_id}").mock(
        return_value=httpx.Response(200, json=_wait_raw(exec_id, "completed"))
    )
    log_row = {
        "id": "row-2",
        "trigger": None,
        "step": {"type": "code_step", "description": "Run script", "deleted": False},
        "status": "completed",
        "execution_time_ms": 10,
        "created": "2026-08-13T00:00:00Z",
        "updated": "2026-08-13T00:00:00Z",
        "error": None,
        "error_description": None,
        "detailed_log": {"stdout": "SENTINEL_LOG_BODY", "traceback": None},
    }
    respx.get(f"{exec_base}/{exec_id}/history").mock(
        return_value=httpx.Response(200, json=[log_row])
    )

    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--wait",
            "--poll-interval",
            "1",
        ],
    )

    assert result.exit_code == 0
    assert "Run script" in result.stdout
    assert "SENTINEL_LOG_BODY" not in result.stdout


@respx.mock
def test_start_wait_survives_a_transient_history_fetch_error(monkeypatch):
    """A dropped connection or a 5xx on `_RunStream`'s own
    get_execution_history() call must not abort the wait — that's the same
    bug BCLI-012 fixed for the status poll, one endpoint over. The run still
    reaches its correct terminal status and exit code; only that one poll's
    render is skipped."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    exec_id = _START_RESULT["execution_id"]
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    exec_base = f"{FAKE_BASE_URL}/api/automation2/automation-execution"
    respx.get(f"{exec_base}/{exec_id}").mock(
        side_effect=[
            httpx.Response(200, json=_wait_raw(exec_id, "active")),
            httpx.Response(200, json=_wait_raw(exec_id, "active")),
            httpx.Response(200, json=_wait_raw(exec_id, "completed")),
        ]
    )
    trigger_row = {
        "id": "row-1",
        "trigger": {"type": "manual", "description": "Manual", "deleted": False},
        "step": None,
        "status": "completed",
        "execution_time_ms": 5,
        "created": "2026-08-13T00:00:00Z",
        "updated": "2026-08-13T00:00:00Z",
        "error": None,
        "error_description": None,
        "detailed_log": None,
    }
    respx.get(f"{exec_base}/{exec_id}/history").mock(
        side_effect=[
            httpx.Response(200, json=[]),
            httpx.Response(500, json={"detail": "temporarily unavailable"}),
            httpx.Response(200, json=[trigger_row]),
        ]
    )

    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--wait",
            "--poll-interval",
            "1",
        ],
    )

    assert result.exit_code == 0
    assert result.stdout.count("Manual") == 1


@respx.mock
def test_start_wait_history_4xx_surfaces_immediately(monkeypatch):
    """A 4xx from get_execution_history() (e.g. a malformed request) is not
    transient — it must surface right away as a command error, not be
    retried until the wait's own --timeout is reached."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    exec_id = _START_RESULT["execution_id"]
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    exec_base = f"{FAKE_BASE_URL}/api/automation2/automation-execution"
    status_route = respx.get(f"{exec_base}/{exec_id}").mock(
        return_value=httpx.Response(200, json=_wait_raw(exec_id, "active"))
    )
    history_route = respx.get(f"{exec_base}/{exec_id}/history").mock(
        return_value=httpx.Response(400, json={"detail": "bad request"})
    )

    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--wait",
            "--poll-interval",
            "1",
        ],
    )

    assert result.exit_code == 1
    assert status_route.call_count == 1
    assert history_route.call_count == 1


def test_start_wait_json_output_is_valid_json_only(monkeypatch):
    """--json --wait: stdout is exactly one JSON blob — no interleaved
    streaming text — carrying status/timed_out/polls alongside start's
    existing keys."""
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": _START_RESULT["execution_id"],
            "status": "completed",
            "timed_out": False,
            "polls": 2,
        },
    )

    result = runner.invoke(
        cli.app,
        ["automations", "start", "--yes", "flow", "-r", "rec-1", "--wait", "--json"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["execution_id"] == _START_RESULT["execution_id"]
    assert payload["record_id"] == _START_RESULT["record_id"]
    assert payload["raw"] == _START_RESULT["raw"]
    assert payload["status"] == "completed"
    assert payload["timed_out"] is False
    assert payload["polls"] == 2


def test_start_show_logs_implies_wait_and_adds_steps_to_json(monkeypatch):
    """--show-logs alone (no --wait) still waits, and --json --show-logs
    adds the full step history under "steps"."""
    history = [
        {
            "id": "row-1",
            "kind": "trigger",
            "type": "manual",
            "description": "Manual",
            "status": "completed",
            "duration_ms": 5,
            "started_at": None,
            "finished_at": None,
            "error": None,
            "detailed_log": None,
        }
    ]
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": _START_RESULT["execution_id"],
            "status": "completed",
            "timed_out": False,
            "polls": 1,
        },
    )
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: history)

    result = runner.invoke(
        cli.app,
        [
            "automations",
            "start",
            "--yes",
            "flow",
            "-r",
            "rec-1",
            "--show-logs",
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "completed"  # proves --show-logs implied --wait
    assert payload["steps"] == history


def test_start_wait_exit_code_reuses_runs_view_wait_mapping(monkeypatch):
    """`start --wait`'s exit code comes from the same completed/failed/
    cancelled/timeout/paused mapping `runs view --wait` uses — a failed run
    exits 1, matching that shared logic rather than a second copy of it."""
    monkeypatch.setattr(
        auto_tools, "start_automation", lambda *a, **k: dict(_START_RESULT)
    )
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": _START_RESULT["execution_id"],
            "status": "failed",
            "timed_out": False,
            "polls": 3,
        },
    )

    result = runner.invoke(
        cli.app, ["automations", "start", "--yes", "flow", "-r", "rec-1", "--wait"]
    )

    assert result.exit_code == 1


def test_runs_view_rejects_non_uuid(monkeypatch):
    """An api_name (or truncated id) must fail with a pointer to a real id,
    not a bare 404 from the API — and must not even call the tool."""
    called = []
    monkeypatch.setattr(
        auto_tools, "get_execution", lambda *a, **k: called.append(1) or {}
    )
    result = runner.invoke(cli.app, ["automations", "runs", "view", "llm_comparison"])
    assert result.exit_code == 1
    assert "not an execution UUID" in result.stderr
    assert not called  # guarded before any API call


def test_runs_view_no_steps_skips_history(monkeypatch):
    """view fetches summary + step trace; --no-steps skips the history call."""
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    hist_calls = []
    monkeypatch.setattr(
        auto_tools,
        "get_execution",
        lambda *a, **k: {"execution_id": uuid, "status": "completed"},
    )
    monkeypatch.setattr(
        auto_tools,
        "get_execution_history",
        lambda *a, **k: hist_calls.append(1) or [],
    )

    both = runner.invoke(cli.app, ["automations", "runs", "view", uuid])
    assert both.exit_code == 0
    assert len(hist_calls) == 1  # steps fetched by default

    summary_only = runner.invoke(
        cli.app, ["automations", "runs", "view", uuid, "--no-steps"]
    )
    assert summary_only.exit_code == 0
    assert len(hist_calls) == 1  # unchanged: history not fetched again


def test_runs_view_without_wait_makes_exactly_one_status_call(monkeypatch):
    """Without --wait, behaviour is unchanged: one get_execution call, no
    wait_for_execution call at all, exit 0 whatever the status."""
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    calls = []
    monkeypatch.setattr(
        auto_tools,
        "get_execution",
        lambda *a, **k: calls.append(1) or {"execution_id": uuid, "status": "active"},
    )
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: [])

    def boom(*a, **k):
        raise AssertionError("wait_for_execution must not run without --wait")

    monkeypatch.setattr(auto_tools, "wait_for_execution", boom)

    result = runner.invoke(cli.app, ["automations", "runs", "view", uuid])
    assert result.exit_code == 0
    assert len(calls) == 1


def test_runs_view_wait_rejects_negative_timeout(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    result = runner.invoke(
        cli.app,
        ["automations", "runs", "view", uuid, "--wait", "--timeout", "-1"],
    )
    assert result.exit_code == 2


@pytest.mark.parametrize("poll_interval", ["-1", "0"])
def test_runs_view_wait_rejects_non_positive_poll_interval(monkeypatch, poll_interval):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    result = runner.invoke(
        cli.app,
        [
            "automations",
            "runs",
            "view",
            uuid,
            "--wait",
            "--poll-interval",
            poll_interval,
        ],
    )
    assert result.exit_code == 2


@pytest.mark.parametrize(
    "status,timed_out,expected_exit",
    [
        ("completed", False, 0),
        ("failed", False, 1),
        ("cancelled", False, 1),
        ("paused", False, 3),
        ("paused_by_automation", False, 3),
        ("paused_by_failure", False, 3),
        ("active", True, 3),
        ("blocked", True, 3),
    ],
)
def test_runs_view_wait_exit_codes(monkeypatch, status, timed_out, expected_exit):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": uuid,
            "status": status,
            "timed_out": timed_out,
            "polls": 3,
            "automation_api_name": "flow",
            "record_id": None,
            "started_at": None,
            "finished_at": None,
        },
    )
    result = runner.invoke(
        cli.app, ["automations", "runs", "view", uuid, "--wait", "--no-steps"]
    )
    assert result.exit_code == expected_exit


def test_runs_view_wait_timeout_message_avoids_failure_language(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": uuid,
            "status": "active",
            "timed_out": True,
            "polls": 42,
            "automation_api_name": "flow",
            "record_id": None,
            "started_at": None,
            "finished_at": None,
        },
    )
    result = runner.invoke(
        cli.app, ["automations", "runs", "view", uuid, "--wait", "--no-steps"]
    )
    assert result.exit_code == 3
    out = result.stdout.lower()
    assert "failed" not in out
    assert "stalled" not in out
    assert "stuck" not in out
    assert "may still complete" in out
    assert f"kizen automations runs view {uuid}" in out
    assert "--timeout" in out


@pytest.mark.parametrize("status", ["blocked", "active"])
def test_runs_view_notes_a_queued_run(monkeypatch, status):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    monkeypatch.setattr(
        auto_tools,
        "get_execution",
        lambda *a, **k: {
            "execution_id": uuid,
            "status": status,
            "automation_api_name": "flow",
            "record_id": None,
            "started_at": "2026-12-08T09:01:17Z",
            "finished_at": None,
        },
    )
    result = runner.invoke(cli.app, ["automations", "runs", "view", uuid, "--no-steps"])
    assert result.exit_code == 0
    assert (_QUEUED_LINE in result.stdout) is (status == "blocked")


def test_runs_view_wait_paused_names_resume(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": uuid,
            "status": "paused",
            "timed_out": False,
            "polls": 3,
            "automation_api_name": "flow",
            "record_id": None,
            "started_at": None,
            "finished_at": None,
        },
    )
    result = runner.invoke(
        cli.app, ["automations", "runs", "view", uuid, "--wait", "--no-steps"]
    )
    assert result.exit_code == 3
    assert f"kizen automations runs resume {uuid}" in result.stdout


def test_runs_view_wait_paused_by_failure_says_needs_a_human(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": uuid,
            "status": "paused_by_failure",
            "timed_out": False,
            "polls": 3,
            "automation_api_name": "flow",
            "record_id": None,
            "started_at": None,
            "finished_at": None,
        },
    )
    result = runner.invoke(
        cli.app, ["automations", "runs", "view", uuid, "--wait", "--no-steps"]
    )
    assert result.exit_code == 3
    assert "may still complete" not in result.stdout.lower()
    assert f"kizen automations runs resume {uuid}" in result.stdout


def test_runs_view_wait_success_renders_summary_and_json_still_works(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    monkeypatch.setattr(
        auto_tools,
        "wait_for_execution",
        lambda *a, **k: {
            "execution_id": uuid,
            "status": "completed",
            "timed_out": False,
            "polls": 3,
            "automation_api_name": "flow",
            "record_id": None,
            "started_at": "2026-08-13T00:00:00Z",
            "finished_at": "2026-08-13T00:05:00Z",
        },
    )
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: [])
    result = runner.invoke(
        cli.app, ["automations", "runs", "view", uuid, "--wait", "--json"]
    )
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "completed"


def test_runs_view_surfaces_paused_on_step(monkeypatch):
    """paused_on_step is surfaced whenever the execution GET carries it, with
    or without --wait — it names the exact step and whether it branches."""
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    monkeypatch.setattr(
        auto_tools,
        "get_execution",
        lambda *a, **k: {
            "execution_id": uuid,
            "status": "paused_by_failure",
            "paused_on_step": {
                "id": "52ced4b6-0000-4000-8000-000000000009",
                "type": "create_related_entity",
                "branching_step": False,
                "label": "Action: Create Related Entity",
            },
        },
    )
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: [])
    result = runner.invoke(cli.app, ["automations", "runs", "view", uuid, "--no-steps"])
    assert result.exit_code == 0
    assert "Action: Create Related Entity" in result.stdout


def test_runs_list_table_shows_full_execution_id(monkeypatch):
    execs = load_fixture("executions/list_record_test.json")
    monkeypatch.setattr(auto_tools, "list_executions", lambda *a, **k: execs)
    result = runner.invoke(cli.app, ["automations", "runs", "list", "record_test"])
    assert result.exit_code == 0
    # Full id present and not the truncated "…" form the old table used.
    assert execs[0]["execution_id"] in result.stdout


def test_runs_logs_rejects_non_uuid(monkeypatch):
    called = []
    monkeypatch.setattr(
        auto_tools, "get_execution_history", lambda *a, **k: called.append(1) or []
    )
    result = runner.invoke(cli.app, ["automations", "runs", "logs", "llm_comparison"])
    assert result.exit_code == 1
    assert "not an execution UUID" in result.stderr
    assert not called


def test_runs_logs_renders_known_detailed_log_shapes(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    entries = [
        {
            "id": "e1",
            "kind": "step",
            "type": "code_step",
            "description": "Run Python 3.13 Code",
            "status": "failed",
            "detailed_log": {"stdout": "", "traceback": "NameError: name 'foo'"},
        },
        {
            "id": "e2",
            "kind": "step",
            "type": "code_step",
            "description": "Send welcome email",
            "status": "completed",
            "detailed_log": {"logs": ["starting", "sent"]},
        },
        {
            "id": "e3",
            "kind": "step",
            "type": "initialize_variable",
            "description": "org_match = 'No'",
            "status": "completed",
            "detailed_log": None,
        },
    ]
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: entries)
    result = runner.invoke(cli.app, ["automations", "runs", "logs", uuid])
    assert result.exit_code == 0
    assert "NameError: name 'foo'" in result.stdout
    assert "starting" in result.stdout
    assert "sent" in result.stdout
    # The row with no detailed_log isn't rendered at all.
    assert "initialize_variable" not in result.stdout


def test_runs_logs_code_step_full_audit_shape_is_not_dropped(monkeypatch):
    """A real code_step's detailed_log carries logs alongside inputs/values/
    http_requests/duration — the narrow `"logs" in log` check must not
    intercept it and silently drop the rest (the shape §4 of the item's
    Context calls the most diagnostically valuable)."""
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    entries = [
        {
            "id": "e1",
            "kind": "step",
            "type": "code_step",
            "description": "Call sender API",
            "status": "completed",
            "detailed_log": {
                "logs": ["hello"],
                "inputs": {"x": 1},
                "values": {"y": 2},
                "duration": 2.246,
                "http_requests": {"count": 1, "requests": [{"url": "https://x"}]},
            },
        },
    ]
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: entries)
    result = runner.invoke(cli.app, ["automations", "runs", "logs", uuid])
    assert result.exit_code == 0
    assert "http_requests" in result.stdout
    assert "inputs" in result.stdout
    assert "values" in result.stdout
    assert "duration" in result.stdout
    assert "hello" in result.stdout


def test_runs_logs_no_logs_exits_0_with_pointer(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    entries = [
        {
            "id": "e1",
            "kind": "step",
            "type": "initialize_variable",
            "description": "x",
            "status": "completed",
            "detailed_log": None,
        }
    ]
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: entries)
    result = runner.invoke(cli.app, ["automations", "runs", "logs", uuid])
    assert result.exit_code == 0
    assert "outputs.log" in result.stdout
    assert "code-steps" in result.stdout


def test_runs_logs_json_emits_raw_blobs(monkeypatch):
    uuid = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
    entries = [
        {
            "id": "e1",
            "kind": "step",
            "type": "code_step",
            "description": "d",
            "status": "completed",
            "detailed_log": {"logs": ["hi"]},
        },
        {
            "id": "e2",
            "kind": "step",
            "type": "initialize_variable",
            "description": "d2",
            "status": "completed",
            "detailed_log": None,
        },
    ]
    monkeypatch.setattr(auto_tools, "get_execution_history", lambda *a, **k: entries)
    result = runner.invoke(cli.app, ["automations", "runs", "logs", uuid, "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert len(payload) == 1
    assert payload[0]["index"] == 1
    assert payload[0]["detailed_log"] == {"logs": ["hi"]}


# ---------------------------------------------------------------------------
# Commands that execute live ask first (`--yes` skips); `runs pause` doesn't.
# ---------------------------------------------------------------------------

RUN_ID = "2461cd64-c82c-406c-a6fd-f27e4918e31e"
STEP_ID = "0b6c0e0c-3f43-4c8e-9d5e-2a1f0c9d7e11"


def _gate_start(monkeypatch):
    writes = []

    def fake_start(api_name, record_id, *, variables=None):
        writes.append(api_name)
        return {"execution_id": "e1", "record_id": record_id, "raw": {}}

    monkeypatch.setattr(auto_tools, "start_automation", fake_start)
    return ["automations", "start", "flow", "-r", "rec-1", "--var", "a=1"], writes


def _gate_start_wait(monkeypatch):
    writes = []

    def fake_start_and_wait(api_name, record_id, **kw):
        writes.append(api_name)
        return {"execution_id": None, "status": "completed", "timed_out": False}

    monkeypatch.setattr(auto_tools, "start_and_wait", fake_start_and_wait)
    return ["automations", "start", "flow", "--wait"], writes


def _roundtrip_result(api_name, execute):
    result = {
        "env": "testenv",
        "api_name": api_name,
        "id": "a1",
        "revision_before": 4,
        "n_steps": 2,
        "n_triggers": 1,
        "validation_problems": [],
        "payload": {},
        "executed": execute,
    }
    if execute:
        result.update(revision_after=5, drift=[])
    return result


def _fake_roundtrip(monkeypatch, problems=()):
    """Stub roundtrip_automation; returns the list of `execute` values it got."""
    calls = []

    def fake_roundtrip(api_name, execute=False):
        calls.append(execute)
        result = _roundtrip_result(api_name, execute and not problems)
        return {**result, "validation_problems": list(problems)}

    monkeypatch.setattr(auto_tools, "roundtrip_automation", fake_roundtrip)
    return calls


def _gate_roundtrip(monkeypatch):
    writes = []

    def fake_roundtrip(api_name, execute=False):
        if execute:
            writes.append(api_name)
        return _roundtrip_result(api_name, execute)

    monkeypatch.setattr(auto_tools, "roundtrip_automation", fake_roundtrip)
    return ["automations", "roundtrip", "flow", "--execute"], writes


def _fake_run(monkeypatch):
    monkeypatch.setattr(
        auto_tools,
        "get_execution",
        lambda execution_id: {
            "execution_id": execution_id,
            "status": "running",
            "automation_api_name": "flow",
        },
    )


# verb -> (tool function it calls, the verb's required flags)
RUN_VERBS = {
    "resume": ("resume_execution", []),
    "cancel": ("cancel_execution", []),
    "skip-and-resume": ("skip_and_resume_execution", ["--skip-step", STEP_ID]),
    "debug-sendit": ("debug_sendit", []),
    "debug-rerun": ("debug_rerun", ["--step", STEP_ID]),
    "debug-restart": ("debug_restart", ["--step", STEP_ID]),
    "debug-step": ("debug_step", ["--history", "h1", "--action", "execute"]),
}


def _gate_run_verb(verb, monkeypatch):
    _fake_run(monkeypatch)
    tool, flags = RUN_VERBS[verb]
    writes = []

    def fake_action(execution_id, *args):
        writes.append(execution_id)
        return {
            "env": "testenv",
            "execution_id": execution_id,
            "status_before": "running",
            "status_after": "cancelled",
        }

    monkeypatch.setattr(auto_tools, tool, fake_action)
    return ["automations", "runs", verb, RUN_ID, *flags], writes


GATED = [
    pytest.param(_gate_start, id="start"),
    pytest.param(_gate_start_wait, id="start-wait"),
    pytest.param(_gate_roundtrip, id="roundtrip-execute"),
    *(
        pytest.param(functools.partial(_gate_run_verb, verb), id=f"runs-{verb}")
        for verb in RUN_VERBS
    ),
]


@pytest.mark.parametrize("gate", GATED)
def test_gated_command_without_terminal_exits_2_and_never_writes(monkeypatch, gate):
    argv, writes = gate(monkeypatch)
    result = runner.invoke(cli.app, argv)
    assert result.exit_code == 2, result.output
    assert "can't prompt" in result.stderr
    assert not writes


@pytest.mark.parametrize("gate", GATED)
def test_gated_command_declined_exits_1_and_never_writes(monkeypatch, terminal, gate):
    argv, writes = gate(monkeypatch)
    result = runner.invoke(cli.app, argv, input="n\n")
    assert result.exit_code == 1, result.output
    assert "aborted" in result.stdout
    assert not writes


@pytest.mark.parametrize("gate", GATED)
def test_gated_command_accepted_writes_once(monkeypatch, terminal, gate):
    argv, writes = gate(monkeypatch)
    result = runner.invoke(cli.app, argv, input="y\n")
    assert result.exit_code == 0, result.output
    assert len(writes) == 1


@pytest.mark.parametrize("gate", GATED)
def test_gated_command_yes_writes_once_and_stdout_is_json(monkeypatch, terminal, gate):
    argv, writes = gate(monkeypatch)
    # No input: a prompt would read EOF and fail the invocation.
    result = runner.invoke(cli.app, [*argv, "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert len(writes) == 1
    json.loads(result.stdout)


def test_start_prompt_names_env_record_and_variable_count(monkeypatch, terminal):
    argv, _ = _gate_start(monkeypatch)
    result = runner.invoke(cli.app, argv, input="n\n")
    assert "Start flow in testenv on rec-1 with 1 seeded variable(s)?" in plain(
        result.stdout
    )


def test_start_prompt_says_global_without_a_record(monkeypatch, terminal):
    argv, _ = _gate_start_wait(monkeypatch)
    result = runner.invoke(cli.app, argv, input="n\n")
    assert "on global with 0 seeded variable(s)?" in plain(result.stdout)


def test_roundtrip_execute_previews_without_writing_then_puts(monkeypatch, terminal):
    calls = _fake_roundtrip(monkeypatch)
    result = runner.invoke(
        cli.app, ["automations", "roundtrip", "flow", "--execute"], input="y\n"
    )
    assert result.exit_code == 0, result.output
    assert calls == [False, True]
    assert "testenv" in result.stdout and "rev 4" in result.stdout


def test_roundtrip_execute_yes_makes_one_execute_call(monkeypatch):
    """The preview read still comes first, so its warnings print before the PUT."""
    calls = _fake_roundtrip(monkeypatch)
    result = runner.invoke(
        cli.app, ["automations", "roundtrip", "flow", "--execute", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert calls == [False, True]


def test_roundtrip_without_execute_never_executes(monkeypatch):
    calls = _fake_roundtrip(monkeypatch)
    result = runner.invoke(cli.app, ["automations", "roundtrip", "flow"])
    assert result.exit_code == 0, result.output
    assert calls == [False]


def test_roundtrip_execute_with_validation_problems_never_prompts(
    monkeypatch, terminal
):
    calls = _fake_roundtrip(monkeypatch, problems=["bad"])
    # No input: a prompt would read EOF and fail differently.
    result = runner.invoke(cli.app, ["automations", "roundtrip", "flow", "--execute"])
    assert result.exit_code == 1, result.output
    assert calls == [False]
    assert "FAILED" in result.stdout
    assert "?" not in result.stdout


def test_runs_cancel_prompt_shows_the_run(monkeypatch, terminal):
    argv, _ = _gate_run_verb("cancel", monkeypatch)
    result = runner.invoke(cli.app, argv, input="n\n")
    assert "flow" in result.stdout and RUN_ID in result.stdout
    assert "status running" in plain(result.stdout)
    assert "Cancel this run? It can't be undone." in plain(result.stdout)


def test_runs_debug_rerun_prompt_shows_the_step(monkeypatch, terminal):
    argv, _ = _gate_run_verb("debug-rerun", monkeypatch)
    result = runner.invoke(cli.app, argv, input="n\n")
    assert f"step: {STEP_ID}" in plain(result.stdout)


def test_runs_cancel_yes_json_reports_status_before_and_after(monkeypatch):
    argv, _ = _gate_run_verb("cancel", monkeypatch)
    result = runner.invoke(cli.app, [*argv, "--yes", "--json"])
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout)
    assert out["status_before"] == "running"
    assert out["status_after"] == "cancelled"


def test_runs_pause_never_prompts(monkeypatch):
    paused = []

    def fake_pause(execution_id):
        paused.append(execution_id)
        return {"status_before": "running", "status_after": "paused"}

    monkeypatch.setattr(auto_tools, "pause_execution", fake_pause)
    # No terminal and no --yes: any prompt would exit 2.
    result = runner.invoke(cli.app, ["automations", "runs", "pause", RUN_ID])
    assert result.exit_code == 0, result.output
    assert paused == [RUN_ID]
    result = runner.invoke(cli.app, ["automations", "runs", "pause", RUN_ID, "--json"])
    assert json.loads(result.stdout)["status_after"] == "paused"


def test_config_error_exits_nonzero(monkeypatch):
    from kizen_builder.config import ConfigError

    def boom():
        raise ConfigError("No profile named 'sandbox' in credentials.toml.")

    monkeypatch.setattr(obj_tools, "list_objects", boom)
    result = runner.invoke(cli.app, ["objects", "list"])
    assert result.exit_code == 1
    assert "No profile named 'sandbox'" in result.stderr


def test_apply_reads_plan_from_stdin_with_yes(monkeypatch):
    from kizen_builder.tools.plans import ApplyResult, OperationResult

    applied = {}

    def fake_apply(plan):
        applied["plan_id"] = plan.id
        return ApplyResult(
            plan_id=plan.id,
            env=plan.env,
            results=[
                OperationResult(
                    key=op.key,
                    kind=op.kind,
                    action=op.action,
                    status="ok",
                    server_uuid="srv-1",
                )
                for op in plan.operations
            ],
        )

    monkeypatch.setattr(plan_tools, "apply_plan", fake_apply)

    from kizen_builder.tools.plans import Plan, PlanOperation, plan_to_json

    plan = Plan.build(
        env="testenv",
        summary="test",
        operations=[
            PlanOperation(
                action="create",
                kind="field",
                key="invoice.total",
                preview={},
                payload={"name": "total"},
                parent_object_uuid="11111111-1111-4111-8111-111111111111",
            )
        ],
    )
    result = runner.invoke(
        cli.app, ["apply", "--yes", "--json"], input=plan_to_json(plan)
    )
    assert result.exit_code == 0, result.output
    assert applied["plan_id"] == plan.id
    out = json.loads(result.stdout)
    assert out["results"][0]["status"] == "ok"


def test_apply_enriches_known_enum_choice_failures(monkeypatch):
    """BCLI-015: `kizen apply` is the documented second half of plan/apply
    (the dry-run message tells users to feed --dry-run --json output to it),
    so a failed automation op must get the same known-choices enrichment
    `_run_mutation` gives a direct --yes create."""
    from kizen_builder.tools.plans import ApplyResult, OperationResult

    def fake_apply(plan):
        return ApplyResult(
            plan_id=plan.id,
            env=plan.env,
            results=[
                OperationResult(
                    key=op.key,
                    kind=op.kind,
                    action=op.action,
                    status="failed",
                    message='HTTP 400: "bogus" is not a valid choice.',
                    raw={
                        "step_assign_owner": {
                            "action_create_related_entity": {
                                "new_entity_owner_type": [
                                    '"bogus" is not a valid choice.'
                                ],
                            },
                        },
                    },
                )
                for op in plan.operations
            ],
        )

    monkeypatch.setattr(plan_tools, "apply_plan", fake_apply)

    from kizen_builder.tools.plans import Plan, PlanOperation, plan_to_json

    plan = Plan.build(
        env="testenv",
        summary="test",
        operations=[
            PlanOperation(
                action="create",
                kind="automation",
                key="onboarding_flow",
                preview={},
                payload={"name": "onboarding flow"},
            )
        ],
    )
    result = runner.invoke(
        cli.app, ["apply", "--yes", "--json"], input=plan_to_json(plan)
    )
    assert result.exit_code == 1, result.output
    out = json.loads(result.stdout)
    message = out["results"][0]["message"]
    assert "assign_from_context_record" in message
    assert "newly_assigned_owner" in message


def test_apply_rejects_garbage_plan():
    result = runner.invoke(cli.app, ["apply", "--yes"], input="{not json")
    assert result.exit_code == 2
    assert "error parsing plan" in result.stderr


def _plain(text: str) -> str:
    """Rendered output without colour codes, box borders or line wrapping."""
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", text).replace("│", " ").split())


def _apply_must_not_run(monkeypatch):
    monkeypatch.setattr(
        plan_tools,
        "apply_plan",
        lambda p: (_ for _ in ()).throw(AssertionError("apply_plan called")),
    )


def _plan_json(business_id=None, *, legacy=False):
    plan = _fake_plan(business_id=business_id)
    data = json.loads(plan_tools.plan_to_json(plan))
    if legacy:
        del data["business_id"]
    return json.dumps(data)


def test_apply_refuses_plan_for_another_business(monkeypatch):
    _apply_must_not_run(monkeypatch)
    result = runner.invoke(
        cli.app, ["apply", "--yes"], input=_plan_json(OTHER_BUSINESS_ID)
    )
    assert result.exit_code == 2, result.output
    err = _plain(result.stderr)
    assert err.startswith("error:")
    assert OTHER_BUSINESS_ID in err
    assert FAKE_BUSINESS_ID in err


def test_apply_plan_file_names_the_business_it_writes_to(monkeypatch, tmp_path):
    monkeypatch.setattr(plan_tools, "apply_plan", _ok_result)
    path = tmp_path / "plan.json"
    path.write_text(_plan_json())
    result = runner.invoke(cli.app, ["apply", "--plan-file", str(path), "--yes"])
    assert result.exit_code == 0, result.output
    assert f"Writing to profile 'testenv' (business_id {FAKE_BUSINESS_ID})" in _plain(
        result.stdout
    )


def test_apply_plan_file_without_yes_still_prompts(monkeypatch, tmp_path):
    _apply_must_not_run(monkeypatch)
    path = tmp_path / "plan.json"
    path.write_text(_plan_json())
    result = runner.invoke(cli.app, ["apply", "--plan-file", str(path)], input="n\n")
    assert result.exit_code == 1, result.output
    assert "aborted" in result.output


def test_apply_legacy_plan_warns_and_applies(monkeypatch):
    monkeypatch.setattr(plan_tools, "apply_plan", _ok_result)
    result = runner.invoke(
        cli.app, ["apply", "--yes", "--json"], input=_plan_json(legacy=True)
    )
    assert result.exit_code == 0, result.output
    assert "predates business binding" in _plain(result.stderr)
    assert json.loads(result.stdout)["results"][0]["status"] == "ok"


def test_apply_from_stdin_without_yes_refuses_to_prompt(monkeypatch):
    _apply_must_not_run(monkeypatch)
    result = runner.invoke(cli.app, ["apply"], input=_plan_json())
    assert result.exit_code == 2, result.output
    err = _plain(result.stderr)
    assert "cannot prompt for confirmation after reading the plan from stdin" in err
    assert "--yes" in err and "--plan-file" in err


# ---------------------------------------------------------------------------
# mutation verbs (plan → preview → confirm → apply)
# ---------------------------------------------------------------------------


def _fake_plan(action="create", business_id=None):
    from kizen_builder.tools.plans import Plan, PlanOperation

    return Plan.build(
        env="testenv",
        business_id=business_id,
        summary="test plan",
        operations=[
            PlanOperation(
                action=action,
                kind="field",
                key="invoice.total",
                preview={"api_name": "total"},
                payload={"name": "total"},
                parent_object_uuid="11111111-1111-4111-8111-111111111111",
                existing_uuid=None
                if action == "create"
                else "22222222-2222-4222-8222-222222222222",
            )
        ],
    )


def _ok_result(plan):
    from kizen_builder.tools.plans import ApplyResult, OperationResult

    return ApplyResult(
        plan_id=plan.id,
        env=plan.env,
        results=[
            OperationResult(
                key=op.key,
                kind=op.kind,
                action=op.action,
                status="skipped" if op.action == "skip" else "ok",
                server_uuid=None if op.action == "skip" else "srv-1",
            )
            for op in plan.operations
        ],
    )


FIELDS_CREATE_ARGS = [
    "fields",
    "create",
    "invoice",
    "--api-name",
    "total",
    "--name",
    "Total",
    "--type",
    "money",
    "--category",
    "Main",
]


def test_fields_create_dry_run_json_emits_plan_and_never_applies(monkeypatch):
    plan = _fake_plan()
    monkeypatch.setattr(field_planners, "plan_create_field", lambda **kw: plan)
    monkeypatch.setattr(
        plan_tools,
        "apply_plan",
        lambda p: (_ for _ in ()).throw(
            AssertionError("apply_plan called on --dry-run")
        ),
    )
    result = runner.invoke(cli.app, [*FIELDS_CREATE_ARGS, "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout)
    assert out["id"] == plan.id
    assert out["operations"][0]["key"] == "invoice.total"


def test_fields_create_confirm_abort_never_applies(monkeypatch):
    monkeypatch.setattr(field_planners, "plan_create_field", lambda **kw: _fake_plan())
    monkeypatch.setattr(
        plan_tools,
        "apply_plan",
        lambda p: (_ for _ in ()).throw(
            AssertionError("apply_plan called after abort")
        ),
    )
    result = runner.invoke(cli.app, FIELDS_CREATE_ARGS, input="n\n")
    assert result.exit_code == 1
    assert "aborted" in result.output


def test_fields_create_yes_applies_and_emits_result_json(monkeypatch):
    applied = {}

    def fake_apply(plan):
        applied["plan_id"] = plan.id
        return _ok_result(plan)

    monkeypatch.setattr(field_planners, "plan_create_field", lambda **kw: _fake_plan())
    monkeypatch.setattr(plan_tools, "apply_plan", fake_apply)
    result = runner.invoke(cli.app, [*FIELDS_CREATE_ARGS, "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert applied  # applied without prompting
    out = json.loads(result.stdout)  # stdout is pure result JSON (preview → stderr)
    assert out["results"][0]["status"] == "ok"


def test_update_with_no_diff_skips_without_prompting(monkeypatch):
    """An all-skip plan applies (as no-ops) without a confirmation prompt."""
    monkeypatch.setattr(
        field_planners, "plan_update_field", lambda **kw: _fake_plan(action="skip")
    )
    monkeypatch.setattr(plan_tools, "apply_plan", _ok_result)
    # no --yes and no input: a prompt would fail the invocation
    result = runner.invoke(
        cli.app, ["fields", "update", "invoice", "total", "--name", "Total"]
    )
    assert result.exit_code == 0, result.output
    assert "no changes" in result.output


def _automation_plan(step_keys):
    from kizen_builder.tools.plans import Plan, PlanOperation

    return Plan.build(
        env="testenv",
        summary="test plan",
        operations=[
            PlanOperation(
                action="create",
                kind="automation",
                key="x",
                preview={"api_name": "x", "step_keys": step_keys},
                payload={"name": "X"},
            )
        ],
    )


def test_automation_dry_run_prints_the_keys_a_read_will_give(monkeypatch):
    keys = {"wait": "s00_delay", "s01_condition": "s01_condition"}
    monkeypatch.setattr(
        auto_planners, "plan_create_automation", lambda spec: _automation_plan(keys)
    )
    spec = json.dumps({"api_name": "x", "name": "X", "steps": []})

    text = runner.invoke(cli.app, ["automations", "create", "--dry-run"], input=spec)
    as_json = runner.invoke(
        cli.app, ["automations", "create", "--dry-run", "--json"], input=spec
    )

    assert text.exit_code == as_json.exit_code == 0, text.output
    assert "step keys after the write: wait → s00_delay\n" in text.stdout
    assert "step_keys=" not in text.stdout
    (op,) = json.loads(as_json.stdout)["operations"]
    assert op["preview"]["step_keys"] == keys


def test_automation_apply_prints_the_keys_the_server_gave(monkeypatch):
    from kizen_builder.tools.plans import ApplyResult, OperationResult

    monkeypatch.setattr(
        auto_planners, "plan_create_automation", lambda spec: _automation_plan({})
    )
    monkeypatch.setattr(
        plan_tools,
        "apply_plan",
        lambda plan: ApplyResult(
            plan_id=plan.id,
            env=plan.env,
            results=[
                OperationResult(
                    key="x",
                    kind="automation",
                    action="create",
                    status="ok",
                    step_keys={"wait": "s00_delay", "still_open": "s01_condition"},
                )
            ],
        ),
    )
    spec = json.dumps({"api_name": "x", "name": "X", "steps": []})

    result = runner.invoke(cli.app, ["automations", "create", "--yes"], input=spec)

    assert result.exit_code == 0, result.output
    assert (
        "step keys after the write: wait → s00_delay, still_open → s01_condition"
        in result.stdout
    )


@pytest.mark.parametrize(
    "spec_api_name, expect",
    [(None, "x"), ("x", "x")],
    ids=["fills", "matches"],
)
def test_automations_update_takes_the_api_name(monkeypatch, spec_api_name, expect):
    seen = {}

    def fake_planner(spec):
        seen["spec"] = spec
        return _fake_plan(action="update")

    monkeypatch.setattr(auto_planners, "plan_update_automation", fake_planner)
    spec = {"name": "X", "type": "global", "steps": []}
    if spec_api_name:
        spec["api_name"] = spec_api_name
    result = runner.invoke(
        cli.app,
        ["automations", "update", "x", "--dry-run"],
        input=json.dumps(spec),
    )
    assert result.exit_code == 0, result.output
    assert seen["spec"]["api_name"] == expect


def test_automations_update_refuses_an_api_name_the_spec_contradicts(monkeypatch):
    monkeypatch.setattr(
        auto_planners,
        "plan_update_automation",
        lambda spec: pytest.fail("planned a mismatched update"),
    )
    spec = json.dumps({"api_name": "y", "name": "X", "steps": []})
    result = runner.invoke(
        cli.app, ["automations", "update", "x", "--dry-run"], input=spec
    )
    assert result.exit_code == 2
    assert "error: the spec's api_name 'y' doesn't match 'x'" in result.stderr


def test_automations_update_from_stdin_requires_yes(monkeypatch):
    monkeypatch.setattr(
        auto_planners,
        "plan_update_automation",
        lambda spec: _fake_plan(action="update"),
    )
    spec = json.dumps({"api_name": "x", "name": "X", "type": "global", "steps": []})
    result = runner.invoke(cli.app, ["automations", "update"], input=spec)
    assert result.exit_code == 2
    assert "cannot prompt" in result.stderr


def test_automations_create_dry_run_reads_spec_from_stdin(monkeypatch):
    seen = {}

    def fake_planner(spec):
        seen["spec"] = spec
        return _fake_plan()

    monkeypatch.setattr(auto_planners, "plan_create_automation", fake_planner)
    spec = {"api_name": "x", "name": "X", "type": "global", "steps": []}
    result = runner.invoke(
        cli.app,
        ["automations", "create", "--dry-run", "--json"],
        input=json.dumps(spec),
    )
    assert result.exit_code == 0, result.output
    assert seen["spec"] == spec
    assert json.loads(result.stdout)["summary"] == "test plan"


def test_automations_diff_reads_spec_from_stdin(monkeypatch):
    seen = {}

    def fake_diff(spec):
        seen["spec"] = spec
        return {
            "env": "testenv",
            "api_name": "x",
            "id": "auto-1",
            "revision": 4,
            "diff": [],
        }

    monkeypatch.setattr(auto_planners, "diff_automation", fake_diff)
    spec = {"api_name": "x", "name": "X", "type": "global", "steps": []}
    result = runner.invoke(
        cli.app, ["automations", "diff", "x"], input=json.dumps(spec)
    )
    assert result.exit_code == 0, result.output
    assert seen["spec"] == spec
    assert "no changes" in result.output


def test_automations_diff_json_emits_full_result(monkeypatch):
    fake_result = {
        "env": "testenv",
        "api_name": "x",
        "id": "auto-1",
        "revision": 4,
        "diff": [
            {
                "path": "steps.76af48bd.action_code_step.script",
                "before": "a",
                "after": "b",
            }
        ],
    }
    monkeypatch.setattr(auto_planners, "diff_automation", lambda spec: fake_result)
    spec = json.dumps({"api_name": "x", "name": "X", "type": "global", "steps": []})
    result = runner.invoke(cli.app, ["automations", "diff", "x", "--json"], input=spec)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == fake_result


def test_automations_diff_renders_change_lines(monkeypatch):
    fake_result = {
        "env": "testenv",
        "api_name": "x",
        "id": "auto-1",
        "revision": 4,
        "diff": [
            {
                "path": "steps.76af48bd.action_code_step.script",
                "before": "a",
                "after": "b",
            }
        ],
    }
    monkeypatch.setattr(auto_planners, "diff_automation", lambda spec: fake_result)
    spec = json.dumps({"api_name": "x", "name": "X", "type": "global", "steps": []})
    result = runner.invoke(cli.app, ["automations", "diff", "x"], input=spec)
    assert result.exit_code == 0, result.output
    assert "1 change" in result.output
    assert "steps.76af48bd.action_code_step.script" in result.output


def test_automations_diff_rejects_mismatched_api_name(monkeypatch):
    spec = json.dumps({"api_name": "x", "name": "X", "type": "global", "steps": []})
    result = runner.invoke(cli.app, ["automations", "diff", "not-x"], input=spec)
    assert result.exit_code == 2
    assert "does not match" in result.stderr


def test_automations_diff_propagates_plan_error(monkeypatch):
    def fake_diff(spec):
        raise auto_planners.PlanError("no automation with api_name 'x'")

    monkeypatch.setattr(auto_planners, "diff_automation", fake_diff)
    spec = json.dumps({"api_name": "x", "name": "X", "type": "global", "steps": []})
    result = runner.invoke(cli.app, ["automations", "diff", "x"], input=spec)
    assert result.exit_code == 1
    assert "no automation with api_name" in result.stderr


def test_plan_star_commands_are_gone():
    result = runner.invoke(cli.app, ["plan-create-field", "invoice"])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# objects create — object type / pipeline flag
# ---------------------------------------------------------------------------


def _capture_object_planner(monkeypatch):
    seen = {}

    def fake(obj_dict):
        seen["obj"] = obj_dict
        return _fake_plan()

    monkeypatch.setattr(object_planners, "plan_create_object", fake)
    return seen


def test_objects_create_defaults_to_standard(monkeypatch):
    seen = _capture_object_planner(monkeypatch)
    result = runner.invoke(
        cli.app,
        [
            "objects",
            "create",
            "--api-name",
            "invoices",
            "--name",
            "Invoices",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["obj"]["object_type"] == "standard"


def test_objects_create_pipeline_flag(monkeypatch):
    seen = _capture_object_planner(monkeypatch)
    result = runner.invoke(
        cli.app,
        [
            "objects",
            "create",
            "--api-name",
            "deals",
            "--name",
            "Deals",
            "--pipeline",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["obj"]["object_type"] == "pipeline"


def test_objects_create_object_type_flag(monkeypatch):
    seen = _capture_object_planner(monkeypatch)
    result = runner.invoke(
        cli.app,
        [
            "objects",
            "create",
            "--api-name",
            "deals",
            "--name",
            "Deals",
            "--object-type",
            "pipeline",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["obj"]["object_type"] == "pipeline"


def test_objects_create_rejects_bad_object_type(monkeypatch):
    _capture_object_planner(monkeypatch)
    result = runner.invoke(
        cli.app,
        [
            "objects",
            "create",
            "--api-name",
            "x",
            "--name",
            "X",
            "--object-type",
            "bogus",
            "--dry-run",
        ],
    )
    assert result.exit_code == 2
    assert "object-type" in result.stderr


def test_objects_create_api_name_is_optional_and_never_forwarded(monkeypatch):
    seen = _capture_object_planner(monkeypatch)
    result = runner.invoke(
        cli.app, ["objects", "create", "--name", "Invoices", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "api_name" not in seen["obj"]


@pytest.mark.parametrize(
    "api_name, exit_code, says",
    [
        ("invoice", 2, "'Invoices' becomes 'invoices', not 'invoice'"),
        # A stored collision suffix no display name derives.
        ("invoices_AHpZedMd", 1, "'invoices_AHpZedMd' already exists"),
    ],
)
def test_objects_create_checks_api_name_against_live_then_derivation(
    monkeypatch, api_name, exit_code, says
):
    monkeypatch.setattr(
        object_planners,
        "list_objects",
        lambda: [{"id": "x", "api_name": "invoices_AHpZedMd", "display_name": "Bills"}],
    )
    result = runner.invoke(
        cli.app,
        [
            "objects",
            "create",
            "--api-name",
            api_name,
            "--name",
            "Invoices",
            "--dry-run",
        ],
    )
    assert result.exit_code == exit_code, result.output
    assert says in result.stderr


# ---------------------------------------------------------------------------
# fields create — bulk (spec-file / stdin) mode
# ---------------------------------------------------------------------------


def _capture_fields_planner(monkeypatch):
    seen = {}

    def fake(object_api_name, pairs):
        seen["object"] = object_api_name
        seen["pairs"] = pairs
        return _fake_plan()

    monkeypatch.setattr(field_planners, "plan_create_fields", fake)
    return seen


def _capture_single_field_planner(monkeypatch):
    seen = {}

    def fake(object_api_name, field, category=None):
        seen["field"] = field
        return _fake_plan()

    monkeypatch.setattr(field_planners, "plan_create_field", fake)
    return seen


def test_fields_create_relation_flag_unset_sends_no_relation_type(monkeypatch):
    """Without --relation-cardinality the flag adds no relation_type, so the
    server's default applies instead of a CLI-chosen one."""
    seen = _capture_single_field_planner(monkeypatch)
    result = runner.invoke(
        cli.app,
        [
            "fields", "create", "invoice", "--name", "Account",
            "--api-name", "account", "--type", "relationship",
            "--category", "Main", "--relation-target", "accounts", "--dry-run",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert seen["field"]["relation"] == {"target_object": "accounts"}


def test_fields_create_relation_flag_explicit_old_default_is_still_sent(monkeypatch):
    seen = _capture_single_field_planner(monkeypatch)
    result = runner.invoke(
        cli.app,
        [
            "fields", "create", "invoice", "--name", "Account",
            "--api-name", "account", "--type", "relationship",
            "--category", "Main", "--relation-target", "accounts",
            "--relation-cardinality", "many_to_one", "--dry-run",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert seen["field"]["relation"] == {
        "target_object": "accounts",
        "relation_type": "many_to_one",
    }


def test_fields_create_bulk_from_stdin(monkeypatch):
    seen = _capture_fields_planner(monkeypatch)
    spec = [
        {"name": "A", "api_name": "field_a", "field_type": "text", "category": "Main"},
        {
            "name": "B",
            "api_name": "field_b",
            "field_type": "integer",
            "category": "Other",
        },
    ]
    result = runner.invoke(
        cli.app,
        ["fields", "create", "invoice", "--dry-run", "--json"],
        input=json.dumps(spec),
    )
    assert result.exit_code == 0, result.output
    assert seen["object"] == "invoice"
    assert seen["pairs"] == [
        ({"name": "A", "api_name": "field_a", "field_type": "text"}, "Main"),
        ({"name": "B", "api_name": "field_b", "field_type": "integer"}, "Other"),
    ]


def test_fields_create_bulk_from_spec_file(monkeypatch, tmp_path):
    seen = _capture_fields_planner(monkeypatch)
    spec = {
        "category": "Main",
        "fields": [
            {"name": "A", "api_name": "field_a", "field_type": "text"},
        ],
    }
    spec_path = tmp_path / "fields.json"
    spec_path.write_text(json.dumps(spec))
    result = runner.invoke(
        cli.app,
        ["fields", "create", "invoice", "--spec-file", str(spec_path), "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    # spec-level category applied to the field that didn't set its own.
    assert seen["pairs"] == [
        ({"name": "A", "api_name": "field_a", "field_type": "text"}, "Main")
    ]


def test_fields_create_bulk_category_flag_is_default(monkeypatch):
    seen = _capture_fields_planner(monkeypatch)
    spec = [{"name": "A", "api_name": "field_a", "field_type": "text"}]
    result = runner.invoke(
        cli.app,
        ["fields", "create", "invoice", "--category", "Fallback", "--dry-run"],
        input=json.dumps(spec),
    )
    assert result.exit_code == 0, result.output
    assert seen["pairs"][0][1] == "Fallback"


def test_fields_create_rejects_flags_and_spec_together(monkeypatch):
    _capture_fields_planner(monkeypatch)
    result = runner.invoke(
        cli.app,
        [
            "fields",
            "create",
            "invoice",
            "--api-name",
            "x",
            "--spec-file",
            "/nonexistent",
        ],
    )
    # --api-name + --spec-file is contradictory; error before reading the file.
    assert result.exit_code == 2
    assert "not both" in result.stderr


def test_fields_create_reserved_name_gives_clean_spec_error():
    """A reserved field api_name surfaces as a clean one-liner, not a raw
    pydantic traceback (the real planner validates before any live call)."""
    result = runner.invoke(
        cli.app,
        [
            "fields",
            "create",
            "patients",
            "--api-name",
            "business_phone",
            "--name",
            "Business Phone",
            "--type",
            "phonenumber",
            "--category",
            "Patient Info",
            "--dry-run",
        ],
    )
    assert result.exit_code == 1
    assert "spec error:" in result.stderr
    assert "Kizen-reserved" in result.stderr
    assert "Traceback" not in result.stderr


_BAD_VARIABLE = {"name": "tags", "data_type": "text", "[/x]": 1}


@pytest.mark.parametrize(
    "argv, spec",
    [
        (
            ["add", "a", "--root"],
            {
                "step_type": "initialize_variable",
                "action_initialize_variable": {"variable": _BAD_VARIABLE},
            },
        ),
        (
            ["edit", "a", "init"],
            {"action_initialize_variable": {"variable": _BAD_VARIABLE}},
        ),
    ],
    ids=["add", "edit"],
)
def test_steps_bad_variable_prints_escaped_spec_errors(monkeypatch, argv, spec):
    payload = {"steps": [{"key": "init", "type": "initialize_variable"}]}
    monkeypatch.setattr(
        auto_tools, "patch_steps", lambda _api, mutate, execute: mutate(payload, {})
    )
    result = runner.invoke(
        cli.app,
        ["automations", "steps", *argv, "--dry-run"],
        input=json.dumps(spec),
    )
    assert result.exit_code == 1
    loc = "spec error: action_initialize_variable.variable"
    assert f"{loc}.data_type: Input should be 'string'" in result.stderr
    assert f"{loc}.[/x]: Extra inputs are not permitted" in result.stderr
    assert "internal:" not in result.stderr


_TO_MANY_RELATED = {
    "action_create_related_entity": {
        "target_custom_object": "encounters",
        "new_entity_name": "Follow-up",
        "new_entity_owner_type": "assign_from_context_record",
        "context_entity_field": "encounters",
    }
}


@pytest.mark.parametrize(
    "argv, spec",
    [
        (
            ["add", "a", "--root"],
            {"key": "create", "step_type": "create_related_entity", **_TO_MANY_RELATED},
        ),
        (["edit", "a", "create"], _TO_MANY_RELATED),
    ],
    ids=["add", "edit"],
)
def test_steps_preview_names_a_planned_default(
    monkeypatch, patch_live_lookups, argv, spec
):
    live_step = {"key": "create", "type": "create_related_entity"}
    steps = [live_step] if "edit" in argv else []
    payload = {"name": "a", "api_name": "a", "type": "record_based", "steps": steps}
    raw = {"custom_object": {"name": "patients"}}

    def patch_steps(_api, mutate, execute):
        report = mutate(payload, raw)
        return {"report": report, "payload": payload, "validation_problems": []}

    monkeypatch.setattr(auto_tools, "patch_steps", patch_steps)
    result = runner.invoke(
        cli.app,
        ["automations", "steps", *argv, "--dry-run", "--json"],
        input=json.dumps(spec),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["report"]["defaults"] == [
        "step 'create' context_entity_field_resolution: 'add_only' "
        "(context_entity_field is to-many)"
    ]


def test_fields_create_single_missing_flags_errors(monkeypatch):
    monkeypatch.setattr(field_planners, "plan_create_field", lambda **kw: _fake_plan())
    # No spec, no --api-name, stdin is a tty (no input) → clean usage error.
    result = runner.invoke(cli.app, ["fields", "create", "invoice"])
    assert result.exit_code == 2
    assert "single-field create needs" in result.stderr


def test_records_list_filter_spec_rendered(monkeypatch, kizen):
    seen = {}

    def fake_search(object_api_name, filters=None, search=None, limit=100):
        seen["filters"] = filters
        return []

    monkeypatch.setattr(record_tools, "search_records", fake_search)
    result = runner.invoke(
        cli.app,
        [
            "records",
            "list",
            "policies_policy",
            "--filter",
            '{"all": [{"field": "ftext", "op": "=", "value": "abc"}]}',
        ],
    )
    assert result.exit_code == 0, result.output
    (group,) = seen["filters"]
    (clause,) = group["filters"]
    assert clause["condition"] == "="
    assert clause["value"] == "abc"


def test_records_list_filter_bad_json_exits_2(kizen):
    result = runner.invoke(
        cli.app, ["records", "list", "tax_lot", "--filter", "{not json"]
    )
    assert result.exit_code == 2
    assert "error: --filter: invalid JSON" in result.stderr


def test_records_list_filter_invalid_spec_exits_2(kizen):
    result = runner.invoke(
        cli.app,
        [
            "records",
            "list",
            "policies_policy",
            "--filter",
            '{"all": [{"field": "ftext", "op": "regex", "value": "x"}]}',
        ],
    )
    assert result.exit_code == 2
    assert "filter error" in result.stderr


@pytest.fixture
def archive_ids(monkeypatch):
    seen: list[list[str]] = []

    def fake_plan_archive(object_api_name, record_ids):
        assert object_api_name == "patients"
        seen.append(record_ids)
        return plan_tools.Plan.build(
            env="testenv", summary="Archive record(s)", operations=[]
        )

    monkeypatch.setattr(record_planners, "plan_archive_records", fake_plan_archive)
    return seen


def test_records_archive_single_id(archive_ids):
    result = runner.invoke(
        cli.app, ["records", "archive", "patients", "rec-1", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert archive_ids == [["rec-1"]]


def test_records_archive_spec_file_csv(archive_ids, tmp_path):
    spec = tmp_path / "ids.csv"
    spec.write_text("id,name\nrec-1,Ada\nrec-2,Grace\n")
    result = runner.invoke(
        cli.app,
        ["records", "archive", "patients", "--spec-file", str(spec), "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert archive_ids == [["rec-1", "rec-2"]]


def test_records_archive_spec_file_json(archive_ids, tmp_path):
    spec = tmp_path / "ids.json"
    spec.write_text(json.dumps([{"id": "rec-1"}, {"id": "rec-2", "name": "x"}]))
    result = runner.invoke(
        cli.app,
        ["records", "archive", "patients", "--spec-file", str(spec), "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert archive_ids == [["rec-1", "rec-2"]]


def test_records_archive_reads_stdin(archive_ids):
    result = runner.invoke(
        cli.app,
        ["records", "archive", "patients", "--dry-run"],
        input='[{"id": "rec-1"}]',
    )
    assert result.exit_code == 0, result.output
    assert archive_ids == [["rec-1"]]


def test_records_archive_row_without_id_names_the_row(archive_ids, tmp_path):
    spec = tmp_path / "ids.csv"
    spec.write_text("id,name\nrec-1,Ada\n,Grace\n")
    result = runner.invoke(
        cli.app, ["records", "archive", "patients", "--spec-file", str(spec)]
    )
    assert result.exit_code == 2
    assert "row 2 has no 'id'" in result.stderr
    assert archive_ids == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["rec-1", "--spec-file", "ids.csv"], "not both"),
        (["rec-1", "rec-2"], "pass one record UUID"),
        # Empty stdin; `_read_records_spec` reports it as unparseable JSON.
        ([], "error"),
    ],
)
def test_records_archive_bad_input_exits_2(archive_ids, args, message):
    result = runner.invoke(cli.app, ["records", "archive", "patients", *args])
    assert result.exit_code == 2
    assert message in result.stderr
    assert archive_ids == []


@pytest.mark.parametrize(("name", "body"), [("ids.csv", "id\n"), ("ids.json", "[]")])
def test_records_archive_empty_spec_file_exits_2(archive_ids, tmp_path, name, body):
    spec = tmp_path / name
    spec.write_text(body)
    result = runner.invoke(
        cli.app, ["records", "archive", "patients", "--spec-file", str(spec)]
    )
    assert result.exit_code == 2
    assert "no records found" in result.stderr
    assert archive_ids == []


def test_records_delete_is_a_removed_stub(archive_ids):
    result = runner.invoke(
        cli.app, ["records", "delete", "patients", "rec-1", "rec-2", "--yes"]
    )
    assert result.exit_code == 2
    assert (
        "records delete was removed; records are archived, not erased: use "
        "kizen records archive <object> <uuid> or --spec-file"
    ) in result.stderr
    assert archive_ids == []
    help_out = runner.invoke(cli.app, ["records", "--help"]).output
    assert "delete" not in help_out


def test_records_unarchive_dry_run_forwards_ids(monkeypatch):
    def fake_plan_unarchive(object_api_name, record_ids):
        assert object_api_name == "patients"
        assert record_ids == ["rec-1"]
        return plan_tools.Plan.build(
            env="testenv", summary="Unarchive 1 record(s)", operations=[]
        )

    monkeypatch.setattr(record_planners, "plan_unarchive_records", fake_plan_unarchive)
    result = runner.invoke(
        cli.app, ["records", "unarchive", "patients", "rec-1", "--dry-run"]
    )
    assert result.exit_code == 0, result.output


def test_records_unarchive_requires_at_least_one_id():
    result = runner.invoke(cli.app, ["records", "unarchive", "patients"])
    assert result.exit_code == 2
    assert "pass at least one record UUID" in result.stderr


# ---------------------------------------------------------------------------
# profiles: init, envs list, checksum refusal surfaced through a command
# ---------------------------------------------------------------------------


def test_init_stores_profile_and_pins_directory(monkeypatch, tmp_path):
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)  # pin is written to cwd
    # Fourth prompt is now "Environment" (a curated name), not a free-typed URL.
    result = runner.invoke(
        cli.app,
        ["init", "--profile", "alpha", "--skip-validation"],
        input="apikey\nuser1\nAAAA\ngo\n",
    )
    assert result.exit_code == 0, result.output
    # Same order as the Kizen UI lists a service account's credentials.
    out = result.output
    assert out.index("API_KEY") < out.index("USER_ID") < out.index("BUSINESS_ID")

    stored = profiles.get_profile("alpha")
    assert stored is not None and stored.business_id == "AAAA"
    assert stored.user_id == "user1"
    assert stored.base_url == "https://app.go.kizen.com"

    # Read the pin file directly (autouse fixture stubs find_pin to None).
    import tomllib

    pin_file = tmp_path / profiles.PIN_RELPATH
    assert pin_file.is_file()
    data = tomllib.loads(pin_file.read_text())
    assert data == {"profile": "alpha", "business_id": "AAAA"}


def test_init_banner_absent_when_not_interactive(monkeypatch, tmp_path):
    """CliRunner's captured stream isn't a real tty, so `_init_is_interactive`
    (which wraps `console.is_terminal`) is already `False` by default — no
    monkeypatching needed to prove the piped/non-interactive case."""
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        cli.app,
        ["init", "--profile", "banner-off", "--skip-validation"],
        input="apikey\nuser1\nCCCC\ngo\n",
    )
    assert result.exit_code == 0, result.output
    assert init_cli._BANNER_TAGLINE not in result.stdout
    assert "::::" not in result.stdout
    assert profiles.get_profile("banner-off") is not None


def test_init_banner_shows_full_art_on_a_wide_terminal(monkeypatch, tmp_path):
    """Interactive, and the (measured, real) terminal is comfortably bigger
    than the 43x22 art: the full art and tagline print.

    `_init_is_interactive` and `shutil.get_terminal_size` are monkeypatched
    directly on the `init` module rather than mutating the shared `console`
    singleton — see `_init_is_interactive`'s docstring for why."""
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(init_cli, "_init_is_interactive", lambda: True)
    monkeypatch.setattr(
        init_cli.shutil, "get_terminal_size", lambda fallback=(80, 24): (120, 40)
    )

    result = runner.invoke(
        cli.app,
        ["init", "--profile", "banner-wide", "--skip-validation"],
        input="apikey\nuser1\nDDDD\ngo\n",
    )
    assert result.exit_code == 0, result.output
    assert init_cli._BANNER_TAGLINE in result.stdout
    assert "::::" in result.stdout  # the halftone art rendered
    assert "KIZEN" not in result.stdout  # not the compact fallback
    assert profiles.get_profile("banner-wide") is not None


def test_init_banner_degrades_to_compact_form_on_narrow_terminal(monkeypatch, tmp_path):
    """Interactive, but the terminal is narrower than the 43-column art: the
    bordered KIZEN wordmark prints instead, not the full halftone art."""
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(init_cli, "_init_is_interactive", lambda: True)
    monkeypatch.setattr(
        init_cli.shutil, "get_terminal_size", lambda fallback=(80, 24): (30, 24)
    )

    result = runner.invoke(
        cli.app,
        ["init", "--profile", "banner-narrow", "--skip-validation"],
        input="apikey\nuser1\nEEEE\ngo\n",
    )
    assert result.exit_code == 0, result.output
    assert init_cli._BANNER_TAGLINE in result.stdout
    assert "KIZEN" in result.stdout
    assert "::::" not in result.stdout
    assert profiles.get_profile("banner-narrow") is not None


def test_init_banner_shows_tagline_only_on_tiny_terminal(monkeypatch, tmp_path):
    """Interactive, but the terminal is too small for even the compact
    fallback: only the plain tagline prints."""
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(init_cli, "_init_is_interactive", lambda: True)
    monkeypatch.setattr(
        init_cli.shutil, "get_terminal_size", lambda fallback=(80, 24): (10, 3)
    )

    result = runner.invoke(
        cli.app,
        ["init", "--profile", "banner-tiny", "--skip-validation"],
        input="apikey\nuser1\nFFFF\ngo\n",
    )
    assert result.exit_code == 0, result.output
    assert init_cli._BANNER_TAGLINE in result.stdout
    assert "KIZEN" not in result.stdout
    assert "::::" not in result.stdout
    assert profiles.get_profile("banner-tiny") is not None


@pytest.mark.parametrize("stdin", ["\n\n\n\n", ""], ids=["bare-enter", "eof"])
def test_init_reprompt_hides_stored_api_key(monkeypatch, tmp_path, stdin):
    """Rich prints a prompt's default even with `password=True`, so re-running
    `init` used to show the stored key in the terminal."""
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    profiles.write_profile(
        profiles.ProfileCreds(
            name="delta",
            api_key="FAKEKEY123",
            business_id="DDDD",
            user_id="user1",
            base_url="https://app.go.kizen.com",
        )
    )
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app, ["init", "--profile", "delta", "--skip-validation"], input=stdin
    )
    assert result.exit_code == 0, result.output
    assert "FAKEKEY123" not in result.output
    assert "Y123" not in result.output
    assert "API_KEY (Enter keeps the stored key):" in result.output
    assert "BUSINESS_ID (DDDD):" in result.output

    stored = profiles.get_profile("delta")
    assert stored is not None and stored.api_key == "FAKEKEY123"


def test_init_api_key_prompt_has_no_empty_default(monkeypatch, tmp_path):
    from kizen_builder import config

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        ["init", "--profile", "epsilon", "--skip-validation"],
        input="apikey\nuser1\nEEEE\ngo\n",
    )
    assert result.exit_code == 0, result.output
    assert "API_KEY: " in result.output
    assert "API_KEY ()" not in result.output


def test_init_environment_picker_resolves_named_host(monkeypatch, tmp_path):
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        ["init", "--profile", "beta", "--skip-validation"],
        input="apikey\nuser1\nBBBB\nfmo\n",
    )
    assert result.exit_code == 0, result.output

    stored = profiles.get_profile("beta")
    assert stored is not None and stored.base_url == "https://app.fmo.kizen.com"


def test_init_environment_picker_rejects_bare_enter(monkeypatch, tmp_path):
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        ["init", "--profile", "zeta", "--skip-validation"],
        input="apikey\nuser1\nZZZZ\n\nintegration\n",
    )
    assert result.exit_code == 0, result.output

    stored = profiles.get_profile("zeta")
    assert stored is not None and stored.base_url == "https://integration.kizen.dev"


def test_init_environment_picker_free_text_url(monkeypatch, tmp_path):
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        ["init", "--profile", "gamma", "--skip-validation"],
        input="apikey\nuser1\nCCCC\nurl\nhttps://self-hosted.example.com\n",
    )
    assert result.exit_code == 0, result.output

    stored = profiles.get_profile("gamma")
    assert stored is not None and stored.base_url == "https://self-hosted.example.com"


def test_init_environment_picker_is_case_insensitive(monkeypatch, tmp_path):
    """Rich's `choices` matching defaults to case-sensitive, so someone typing
    their environment name as they'd naturally capitalize it (e.g. "Go") got
    stuck in an infinite "please select one of the available options" loop
    with no clue why — every retry of the same reasonable word failed."""
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        ["init", "--profile", "epsilon", "--skip-validation"],
        input="apikey\nuser1\nEEEE\nGo\n",
    )
    assert result.exit_code == 0, result.output

    stored = profiles.get_profile("epsilon")
    assert stored is not None and stored.base_url == "https://app.go.kizen.com"


def test_init_environment_picker_mistyped_name_shows_url_hint(monkeypatch, tmp_path):
    """A guess that isn't one of the curated names (e.g. a real tenant host)
    used to loop on Rich's generic "please select one of the available
    options" with no hint that "url" unlocks free-text entry. It should now
    say so directly, and still let the retry succeed."""
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        ["init", "--profile", "delta", "--skip-validation"],
        input="apikey\nuser1\nDDDD\ndzcf.example.com\nurl\nhttps://dzcf.example.com\n",
    )
    assert result.exit_code == 0, result.output
    assert 'Type "url" to enter a custom address instead' in result.output

    stored = profiles.get_profile("delta")
    assert stored is not None and stored.base_url == "https://dzcf.example.com"


def test_init_base_url_flag_accepts_named_host(monkeypatch, tmp_path):
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        [
            "init",
            "--profile",
            "delta",
            "--skip-validation",
            "--base-url",
            "staging",
        ],
        input="apikey\nuser1\nDDDD\n",
    )
    assert result.exit_code == 0, result.output

    stored = profiles.get_profile("delta")
    assert stored is not None and stored.base_url == "https://staging.kizen.com"


def test_init_base_url_flag_rejects_unknown_name(monkeypatch, tmp_path):
    from kizen_builder import config

    config.set_profile_override(None)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        cli.app,
        [
            "init",
            "--profile",
            "epsilon",
            "--skip-validation",
            "--base-url",
            "not-a-real-env",
        ],
        input="apikey\nuser1\nEEEE\n",
    )
    assert result.exit_code == 2, result.output
    assert "unknown environment" in result.stderr


def test_envs_list_json_marks_pinned_profile(monkeypatch):
    from kizen_builder import profiles

    for name, bid in (("alpha", "AAAA"), ("beta", "BBBB")):
        profiles.write_profile(
            profiles.ProfileCreds(
                name, f"k-{name}", bid, f"u-{name}", "https://app.go.kizen.com"
            )
        )
    monkeypatch.setattr(
        profiles, "load_pin", lambda start=None: profiles.Pin("beta", "BBBB", "/x")
    )

    result = runner.invoke(cli.app, ["envs", "list", "--json"])
    assert result.exit_code == 0, result.output
    rows = {r["label"]: r for r in json.loads(result.stdout)}
    assert rows["beta"]["pinned"] is True
    assert rows["alpha"]["pinned"] is False
    assert rows["beta"]["source"] == "profile"


def test_command_refuses_when_pin_business_id_mismatches(monkeypatch):
    from kizen_builder import config, profiles

    config.set_profile_override(None)
    profiles.write_profile(
        profiles.ProfileCreds("alpha", "k", "AAAA", "u", "https://app.go.kizen.com")
    )
    # Directory claims a different identity than the resolved profile.
    monkeypatch.setattr(
        profiles, "load_pin", lambda start=None: profiles.Pin("alpha", "ZZZZ", "/x")
    )

    result = runner.invoke(cli.app, ["team", "search", "someone"])
    assert result.exit_code == 1
    assert "Refusing" in result.stderr


# ---------------------------------------------------------------------------
# forms & surveys — same factory-built app, smoke-test both command groups
# ---------------------------------------------------------------------------


def test_forms_list_json(monkeypatch):
    fake = [
        {
            "env": "testenv",
            "id": "abc",
            "name": "Contact Us",
            "api_name": "contact_us",
            "n_submissions": 3,
            "template_type": "modern",
            "deleted": False,
        }
    ]
    seen = {}

    def fake_list(*, base_path=None, search=None):
        seen["base_path"] = base_path
        return fake

    monkeypatch.setattr(form_tools, "list_forms", fake_list)
    result = runner.invoke(cli.app, ["forms", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == fake
    assert seen["base_path"] == "/api/forms"


def test_surveys_list_json_uses_surveys_base_path(monkeypatch):
    fake = [
        {
            "env": "testenv",
            "id": "abc",
            "name": "NPS",
            "api_name": "nps",
            "n_submissions": 1,
            "template_type": "modern",
            "deleted": False,
        }
    ]
    seen = {}

    def fake_list(*, base_path=None, search=None):
        seen["base_path"] = base_path
        return fake

    monkeypatch.setattr(form_tools, "list_forms", fake_list)
    result = runner.invoke(cli.app, ["surveys", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == fake
    assert seen["base_path"] == "/api/surveys"


def test_forms_get_table_shows_fields(monkeypatch):
    fake = {
        "env": "testenv",
        "id": "abc",
        "name": "Contact Us",
        "api_name": "contact_us",
        "description": None,
        "template_type": "modern",
        "related_object": "client_client",
        "n_submissions": 0,
        "fields": [
            {
                "id": "f1",
                "api_name": "email",
                "display_name": "Email",
                "field_type": "email",
                "is_required": True,
                "is_hidden": False,
                "order": 0,
                "options": None,
            }
        ],
        "raw": {},
    }
    monkeypatch.setattr(
        form_tools,
        "get_form",
        lambda identifier, base_path=None, include_fields=True: fake,
    )
    result = runner.invoke(cli.app, ["forms", "get", "contact_us"])
    assert result.exit_code == 0, result.output
    assert "Contact Us" in result.stdout
    assert "email" in result.stdout


def test_forms_create_dry_run(monkeypatch):
    def fake_plan_create(spec, *, base_path=None, kind=None):
        assert spec["name"] == "X"
        assert spec["related_object"] == "client_client"
        assert base_path == "/api/forms"
        assert kind == "form"
        return plan_tools.Plan.build(
            env="testenv", summary="Create form 'X'", operations=[]
        )

    monkeypatch.setattr(form_planners, "plan_create_form", fake_plan_create)
    result = runner.invoke(
        cli.app,
        [
            "forms",
            "create",
            "--name",
            "X",
            "--related-object",
            "client_client",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output


def test_forms_fields_list_is_cli_wired(monkeypatch):
    def fake_get_form(identifier, *, base_path=None, include_fields=True):
        assert identifier == "contact_us"
        assert base_path == "/api/forms"
        return {"name": "Contact Us", "fields": []}

    monkeypatch.setattr(form_tools, "get_form", fake_get_form)
    result = runner.invoke(cli.app, ["forms", "fields", "list", "contact_us"])
    assert result.exit_code == 0, result.output


def test_forms_delete_dry_run(monkeypatch):
    def fake_plan_delete(identifier, *, base_path=None, kind=None):
        assert identifier == "contact_us"
        assert base_path == "/api/forms"
        assert kind == "form"
        return plan_tools.Plan.build(
            env="testenv", summary="Delete form 'X'", operations=[]
        )

    monkeypatch.setattr(form_planners, "plan_delete_form", fake_plan_delete)
    result = runner.invoke(cli.app, ["forms", "delete", "contact_us", "--dry-run"])
    assert result.exit_code == 0, result.output


def test_forms_duplicate_dry_run(monkeypatch):
    def fake_plan_duplicate(identifier, *, name=None, base_path=None, kind=None):
        assert identifier == "contact_us"
        assert name == "Copy"
        assert base_path == "/api/forms"
        assert kind == "form"
        return plan_tools.Plan.build(
            env="testenv", summary="Duplicate form 'X'", operations=[]
        )

    monkeypatch.setattr(form_planners, "plan_duplicate_form", fake_plan_duplicate)
    result = runner.invoke(
        cli.app, ["forms", "duplicate", "contact_us", "--name", "Copy", "--dry-run"]
    )
    assert result.exit_code == 0, result.output


_UNPLACED_FORM_ID = "00000000-0000-4000-8000-0000000010f1"
_UNPLACED_FIELDS = [
    {"id": f"00000000-0000-4000-8000-00000000100{i}", "name": name}
    for i, name in enumerate(["first_name", "last_name", "email"], 1)
]


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["yes", "dry-run"])
@pytest.mark.parametrize(
    "group, base, argv, named",
    [
        (
            "forms",
            "/api/forms",
            ["update", _UNPLACED_FORM_ID, "--name", "X"],
            "first_name, last_name, email",
        ),
        (
            "surveys",
            "/api/surveys",
            ["update", _UNPLACED_FORM_ID, "--name", "X"],
            "first_name, last_name, email",
        ),
        (
            "forms",
            "/api/forms",
            ["set-ui", _UNPLACED_FORM_ID, "--spec-file", "SPEC"],
            "leaves off 2 field(s): last_name, email.",
        ),
        (
            "surveys",
            "/api/surveys",
            ["set-ui", _UNPLACED_FORM_ID, "--spec-file", "SPEC"],
            "leaves off 2 field(s): last_name, email.",
        ),
    ],
    ids=["forms-update", "surveys-update", "forms-set-ui", "surveys-set-ui"],
)
def test_form_writes_that_would_delete_a_field_send_nothing(
    group, base, argv, named, dry_run, tmp_path
):
    """A form with no pages loses every field on its next save, and set-ui with
    a partial layout loses the ones it leaves out, so both stop at plan time."""
    spec = tmp_path / "ui.json"
    spec.write_text(json.dumps({"pages": [{"simple": True, "fields": ["first_name"]}]}))
    argv = [str(spec) if a == "SPEC" else a for a in argv]
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        mock.get(f"{FAKE_BASE_URL}{base}/{_UNPLACED_FORM_ID}").mock(
            return_value=httpx.Response(
                200,
                json={"id": _UNPLACED_FORM_ID, "name": "New", "form_ui": {}},
            )
        )
        mock.get(f"{FAKE_BASE_URL}{base}/{_UNPLACED_FORM_ID}/fields").mock(
            return_value=httpx.Response(200, json=_UNPLACED_FIELDS)
        )
        result = runner.invoke(cli.app, [group, *argv, *dry_run, "--yes"])
        writes = [c for c in mock.calls if c.request.method != "GET"]

    assert result.exit_code == 1, result.output
    assert "plan error:" in result.stderr
    assert named in plain(result.stderr)
    assert writes == []


def test_perms_group_renders_resolution_warnings_on_stderr(monkeypatch):
    """`describe_group`'s name resolution is best-effort and reports what it
    couldn't resolve. Those warnings go to stderr so stdout stays pure result
    data in every format; `--json` also carries them in the payload."""
    monkeypatch.setenv("KIZEN_OUTPUT", "terminal")
    view = {
        "id": "g1",
        "name": "Sample Group",
        "user_count": 1,
        "role_count": 1,
        "summary": {},
        "blocks": [],
        "warnings": ["could not resolve object and field names (boom)"],
    }
    monkeypatch.setattr(perm_tools, "resolve_group", lambda ref: {"id": "g1"})
    monkeypatch.setattr(
        perm_tools, "describe_group", lambda gid, include_fields=False: view
    )

    result = runner.invoke(cli.app, ["permissions", "group", "Sample Group", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == view  # stdout is pure result JSON
    assert "warning: could not resolve object and field names" in result.stderr


def test_team_get_json_shows_resolved_roles(monkeypatch):
    d = {
        "id": "m1",
        "full_name": "Alex Example",
        "email": "alex@example.com",
        "title": "Account Manager",
        "roles": [{"id": "r1", "name": "Sales Rep"}],
    }
    monkeypatch.setattr(team_tools, "get_team_member", lambda ref: d)

    result = runner.invoke(cli.app, ["team", "get", "m1", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == d


def test_team_get_reports_ambiguous_ref_as_a_cli_error(monkeypatch):
    def raise_ambiguous(ref):
        raise LookupError(f"team member '{ref}' is ambiguous (2 matches: [...]).")

    monkeypatch.setattr(team_tools, "get_team_member", raise_ambiguous)

    result = runner.invoke(cli.app, ["team", "get", "alex"])

    assert result.exit_code == 1
    assert "ambiguous" in result.stderr


def test_team_update_refuses_role_with_add_role_before_any_api_call(monkeypatch):
    def no_call(*a, **kw):
        raise AssertionError("no API call expected")

    monkeypatch.setattr(perm_tools, "resolve_role", no_call)

    result = runner.invoke(
        cli.app, ["team", "update", "m1", "--role", "Admin", "--add-role", "Sales"]
    )

    assert result.exit_code == 2
    assert "pass either --role or --add-role/--remove-role, not both." in result.stderr


def test_team_update_without_a_role_flag_is_an_error(monkeypatch):
    def no_call(*a, **kw):
        raise AssertionError("no API call expected")

    monkeypatch.setattr(perm_tools, "resolve_role", no_call)

    result = runner.invoke(cli.app, ["team", "update", "m1"])

    assert result.exit_code == 2
    assert "pass --role, or --add-role/--remove-role." in result.stderr


def test_team_update_dry_run_plans_without_writing(monkeypatch):
    from kizen_builder.tools.planners import team as team_planners
    from kizen_builder.tools.plans import Plan, PlanOperation

    calls = {}

    def fake_plan(member, *, set_roles, add, remove):
        calls.update(member=member, set_roles=set_roles, add=add, remove=remove)
        return Plan.build(
            env="testenv",
            summary="Change roles",
            operations=[
                PlanOperation(
                    action="update",
                    kind="team_member",
                    key="Alex Example",
                    payload={
                        "team_member_ids": ["m1"],
                        "role_ids_to_add": ["r-sales"],
                        "role_ids_to_remove": [],
                    },
                    existing_uuid="m1",
                )
            ],
        )

    def no_apply(plan):
        raise AssertionError("dry run must not apply")

    monkeypatch.setattr(
        perm_tools, "resolve_role", lambda ref: {"id": f"r-{ref.lower()}"}
    )
    monkeypatch.setattr(team_planners, "plan_update_team_member_roles", fake_plan)
    monkeypatch.setattr(plan_tools, "apply_plan", no_apply)

    result = runner.invoke(
        cli.app, ["team", "update", "m1", "--add-role", "Sales", "--dry-run", "--json"]
    )

    assert result.exit_code == 0, result.output
    assert calls == {
        "member": "m1",
        "set_roles": None,
        "add": ["r-sales"],
        "remove": [],
    }
    assert json.loads(result.stdout)["operations"][0]["kind"] == "team_member"


# --- mcp-servers -------------------------------------------------------------


@respx.mock
@pytest.mark.parametrize(
    ("args", "check"),
    [
        (
            ["list"],
            lambda d: [s["api_name"] for s in d] == ["readonly", "support_tools"],
        ),
        (
            ["get", "support_tools"],
            lambda d: (
                d["tools"][0]
                == {"group": "custom_objects", "name": "listCustomObjects"}
                and d["upstreams"][0]["server_name"] == "Deep Wiki"
                and "raw" not in d
            ),
        ),
        (["get", "support_tools", "--raw"], lambda d: "sharing_stats" in d),
        (
            ["tools"],
            lambda d: [g["key"] for g in d] == ["custom_knowledge", "custom_objects"],
        ),
        (
            ["history", "support_tools"],
            lambda d: d[-1]["type_name"] == "mcp_server_created",
        ),
        (
            ["upstreams"],
            lambda d: (
                [(s["api_name"], len(s["tools"])) for s in d]
                == [("deep_wiki", 3), ("slack", 0)]
            ),
        ),
    ],
    ids=["list", "get", "get-raw", "tools", "history", "upstreams"],
)
def test_mcp_servers_reads_emit_json(args, check):
    base = f"{FAKE_BASE_URL}/api/mcp-servers"
    detail = load_fixture("mcp_servers/detail.json")
    respx.get(base).respond(json=load_fixture("mcp_servers/list.json"))
    respx.get(f"{base}/tools").respond(json=load_fixture("mcp_servers/tools.json"))
    respx.get(f"{base}/{detail['id']}").respond(json=detail)
    respx.get(f"{base}/{detail['id']}/events-history").respond(
        json=load_fixture("mcp_servers/events_history.json")
    )
    _serve_upstreams()
    flags = [] if "--raw" in args else ["--json"]
    result = runner.invoke(cli.app, ["mcp-servers", *args, *flags])
    assert result.exit_code == 0, result.output
    assert check(json.loads(result.stdout))


def _serve_upstreams() -> respx.Route:
    """Serve the upstream list and deep_wiki's tools; slack's /tools is left
    unrouted, so calling it fails the test. Returns the deep_wiki route."""
    servers = load_fixture("mcp_servers/upstream_servers.json")
    base = f"{FAKE_BASE_URL}/api/mcp-upstream-servers"
    respx.get(base).respond(json=servers)
    return respx.get(f"{base}/{servers['results'][0]['id']}/tools").respond(
        json=load_fixture("mcp_servers/upstream_tools.json")
    )


@respx.mock
def test_mcp_servers_upstreams_csv_lists_tools():
    tools = _serve_upstreams()
    result = runner.invoke(cli.app, ["mcp-servers", "upstreams", "-o", "csv"])
    assert result.exit_code == 0, result.output
    rows = result.stdout.strip().splitlines()
    assert rows[0] == "upstream,name,enabled,description"
    assert [r.split(",")[1] for r in rows[1:]] == [
        "deep_wiki__ask_wiki_question",
        "deep_wiki__read_wiki_contents",
        "deep_wiki__read_wiki_structure",
    ]
    assert tools.call_count == 1


@respx.mock
def test_mcp_servers_upstreams_table():
    _serve_upstreams()
    result = runner.invoke(cli.app, ["mcp-servers", "upstreams"])
    assert result.exit_code == 0, result.output
    assert "needs_authorization" in result.stdout
    assert "Upstream tools" in result.stdout


@respx.mock
def test_mcp_servers_list_csv_names_upstreams():
    respx.get(f"{FAKE_BASE_URL}/api/mcp-servers").respond(
        json=load_fixture("mcp_servers/list.json")
    )
    result = runner.invoke(cli.app, ["mcp-servers", "list", "-o", "csv"])
    assert result.exit_code == 0, result.output
    rows = result.stdout.strip().splitlines()
    assert rows[0].split(",")[:4] == ["api_name", "name", "tools", "upstreams"]
    assert [r.split(",")[3] for r in rows[1:]] == ["", "Deep Wiki"]


@respx.mock
def test_mcp_servers_get_table_shows_upstreams():
    detail = load_fixture("mcp_servers/detail.json")
    base = f"{FAKE_BASE_URL}/api/mcp-servers"
    respx.get(base).respond(json=load_fixture("mcp_servers/list.json"))
    respx.get(f"{base}/{detail['id']}").respond(json=detail)
    result = runner.invoke(cli.app, ["mcp-servers", "get", "support_tools"])
    assert result.exit_code == 0, result.output
    assert "Upstreams" in result.stdout
    assert "Deep Wiki" in result.stdout


def test_mcp_servers_history_changed_column(monkeypatch):
    from kizen_builder.tools import mcp_servers as mcp_tools

    events = load_fixture("mcp_servers/events_history.json")["results"]
    monkeypatch.setattr(mcp_tools, "list_history", lambda ref: events)
    result = runner.invoke(
        cli.app, ["mcp-servers", "history", "support_tools", "-o", "csv"]
    )
    assert result.exit_code == 0, result.output
    rows = result.stdout.strip().splitlines()
    assert rows[0] == "when,event,by,changed"
    assert [r.split(",", 3)[3] for r in rows[1:]] == [
        "—",
        "description",
        "tool_names",
        "—",
    ]
    assert rows[1].split(",")[2] == "user@example.com"


def test_mcp_servers_history_with_no_events(monkeypatch):
    from kizen_builder.tools import mcp_servers as mcp_tools

    monkeypatch.setattr(mcp_tools, "list_history", lambda ref: [])
    result = runner.invoke(cli.app, ["mcp-servers", "history", "support_tools"])
    assert result.exit_code == 0, result.output
    assert "no events yet (Kizen records them a second or so after a change)" in plain(
        result.stdout
    )
