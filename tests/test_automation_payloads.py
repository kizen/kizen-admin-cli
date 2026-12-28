"""Golden tests for the automation plan builder: spec in -> wire payload out.

Encodes the branching model (parent_key + parent_yes_no), the
condition-step action_on_failure rule, manual-trigger auto-injection,
field_ref resolution, and the unsupported-type error contract.
"""

from __future__ import annotations

import copy
import json
import re

import pytest

from kizen_builder.models.spec import AutomationDef
from kizen_builder.models.spec.automations_triggers import trigger_config_field
from kizen_builder.tools import merge_fields
from kizen_builder.tools.findings import SpecProblems
from kizen_builder.tools.planners.automations import (
    _STEP_BUILDERS,
    _TRIGGER_BUILDERS,
    LiveContext,
    _assign_team_member_problem,
    _block_field_for,
    _build_automation_payload,
    _reject_unhonoured_keys,
    _unlaid_rule_warnings,
    diff_automation,
    plan_create_automation,
    plan_update_automation,
)
from kizen_builder.tools.plans import PlanError
from kizen_builder.translate import (
    _NoLookupContext,
    live_to_payload,
    semantic_diff,
    synthesize_step_keys,
)
from tests import builder_keys
from tests.conftest import FIXTURES, fake_get_automation, load_fixture


def _build(spec: dict) -> dict:
    """Validate a spec and run the payload builder against fixture state."""
    auto = AutomationDef.model_validate(spec)
    return _build_automation_payload(auto, LiveContext())


# A raw condition rule that needs no field lookup.
NAME_IS_X = {
    "and": True,
    "query": [
        {
            "and": True,
            "filters": [
                {
                    "type": "fields",
                    "field": "name",
                    "subtype": "non_custom",
                    "condition": "=",
                    "value": "x",
                }
            ],
        }
    ],
}

BRANCHING_SPEC = {
    "api_name": "branching_test",
    "name": "Branching Test",
    "type": "record_based",
    "target_object": "patients",
    "triggers": [
        {
            "trigger_type": "new_entity_created",
            "order": 0,
            "trigger_new_entity_created": {},
        }
    ],
    "steps": [
        {
            "key": "check",
            "step_type": "condition",
            "order": 0,
            "parent_key": None,
            "step_condition": {
                "type": "custom_filter",
                "filter_config": NAME_IS_X,
            },
        },
        {
            "key": "stop_yes",
            "step_type": "stop_execution",
            "order": 1,
            "parent_key": "check",
            "parent_branch": "yes",
        },
        {
            "key": "stop_no",
            "step_type": "stop_execution",
            "order": 2,
            "parent_key": "check",
            "parent_branch": "no",
        },
    ],
}


def test_branching_uses_parent_key_and_parent_yes_no(patch_live_lookups):
    payload = _build(BRANCHING_SPEC)
    by_key = {s["key"]: s for s in payload["steps"]}
    assert by_key["check"]["parent_key"] is None
    assert by_key["stop_yes"]["parent_key"] == "check"
    assert by_key["stop_yes"]["parent_yes_no"] == "yes"
    assert by_key["stop_no"]["parent_yes_no"] == "no"
    # yes_step_ids must never appear — the live API 500s on it
    assert "yes_step_ids" not in by_key["check"]
    assert "no_step_ids" not in by_key["check"]


def test_condition_action_on_failure_forced_to_notify_pause(patch_live_lookups):
    """The API rejects the default notify_continue on condition steps."""
    payload = _build(BRANCHING_SPEC)
    check = next(s for s in payload["steps"] if s["key"] == "check")
    assert check["action_on_failure"] == "notify_pause"


def test_step_and_trigger_id_omitted_when_not_in_spec(patch_live_lookups):
    """A step/trigger with no `id` in the spec gets none in the payload —
    the server assigns a fresh one, same as before this field existed."""
    payload = _build(BRANCHING_SPEC)
    for step in payload["steps"]:
        assert "id" not in step
    for trigger in payload["triggers"]:
        assert "id" not in trigger


def test_step_and_trigger_id_forwarded_when_set_in_spec(patch_live_lookups):
    """A spec seeded from a live read (e.g. `kizen automations show`) can set
    `id` on a step/trigger it isn't changing, to keep that step's identity —
    and its execution history — across the update instead of rotating."""
    spec = dict(BRANCHING_SPEC)
    spec["triggers"] = [{**BRANCHING_SPEC["triggers"][0], "id": "trigger-uuid-123"}]
    spec["steps"] = [
        dict(s, id="check-step-uuid-456") if s["key"] == "check" else s
        for s in BRANCHING_SPEC["steps"]
    ]
    payload = _build(spec)
    by_key = {s["key"]: s for s in payload["steps"]}
    assert by_key["check"]["id"] == "check-step-uuid-456"
    assert "id" not in by_key["stop_yes"]
    assert "id" not in by_key["stop_no"]
    by_type = {t["type"]: t for t in payload["triggers"]}
    assert by_type["new_entity_created"]["id"] == "trigger-uuid-123"
    # the auto-injected manual trigger is genuinely new — no id of its own
    assert "id" not in by_type["manual"]


def test_goal_step_nested_trigger_id_forwarded_when_set_in_spec(patch_live_lookups):
    """A goal step's own wait-until triggers go through `_step_goal`, a
    separate code path from top-level triggers — it needs its own id-echo
    coverage."""
    spec = dict(BRANCHING_SPEC)
    spec["steps"] = [
        BRANCHING_SPEC["steps"][0],
        {
            "key": "goal",
            "step_type": "goal",
            "order": 1,
            "parent_key": "check",
            "parent_branch": "yes",
            "step_goal": {
                "wait_type": "delay",
                "delay_type": "minutes",
                "delay_amount": 5,
                "triggers": [
                    {
                        "trigger_type": "activity_logged",
                        "order": 0,
                        "id": "goal-trigger-uuid-789",
                        "trigger_activity_logged": {"activity_type": "call"},
                    }
                ],
            },
        },
    ]
    payload = _build(spec)
    goal = next(s for s in payload["steps"] if s["key"] == "goal")
    assert goal["step_goal"]["triggers"][0]["id"] == "goal-trigger-uuid-789"


def test_stop_execution_emits_config_block(patch_live_lookups):
    payload = _build(BRANCHING_SPEC)
    stop = next(s for s in payload["steps"] if s["key"] == "stop_yes")
    assert stop["action_stop_execution"] == {"action": "stop_and_complete"}


@pytest.mark.parametrize(
    "block, sent",
    [
        (None, {"action": "stop_and_complete"}),
        ({}, {"action": "stop_and_complete"}),
        ({"notify": False}, {"action": "stop_and_complete", "notify": False}),
        ({"notify": True}, {"action": "stop_and_complete", "notify": True}),
        ({"action": None}, {"action": "stop_and_complete"}),
    ],
)
def test_stop_execution_without_an_action_sends_stop_and_complete(
    patch_live_lookups, block, sent
):
    """Kizen saves a stop with no action, and a run that reaches it never
    finishes (confirmed live 2026-10-30)."""
    spec = dict(BRANCHING_SPEC)
    spec["steps"] = [
        dict(s, action_stop_execution=block) if s["key"] == "stop_yes" else s
        for s in spec["steps"]
    ]
    payload = _build(spec)
    stop = next(s for s in payload["steps"] if s["key"] == "stop_yes")
    assert stop["action_stop_execution"] == sent


@pytest.mark.parametrize(
    "action",
    [
        "stop_and_fail",
        "stop_and_complete",
        "stop_and_cancel",
        "pause_and_error",
        "pause",
    ],
)
def test_stop_execution_all_five_action_options(patch_live_lookups, action):
    """All 5 values are real, confirmed-live wire shapes (captured from one
    automation with one stop_execution step per UI dropdown option — see
    the stop_execution card in `step-types show`) — each must round-trip through
    the planner rather than being silently dropped to {} or rejected by the
    (previously too-narrow) Literal type."""
    spec = dict(BRANCHING_SPEC)
    spec["steps"] = [
        dict(s, action_stop_execution={"action": action, "notify": True})
        if s["key"] == "stop_yes"
        else s
        for s in spec["steps"]
    ]
    payload = _build(spec)
    stop = next(s for s in payload["steps"] if s["key"] == "stop_yes")
    assert stop["action_stop_execution"] == {"action": action, "notify": True}


def test_modify_related_entities_relationship_field_ref_resolves(patch_live_lookups):
    """Regression for the reported bug: `relationship_field_ref` (the
    documented spec field) was silently ignored by the builder, which only
    ever read `automation_target_relationship_fields` — a user following the
    docs got a 400 ("automation_target_relationship_fields should be set")
    with no indication why. Now folded in as a single-hop convenience alias,
    and list entries also accept dotted 'object.field' refs, not just UUIDs.
    """
    patients = load_fixture("objects/patients.json")
    encounters_rel = next(
        f for f in patients["fields"] if f["api_name"] == "encounters"
    )
    spec = {
        "api_name": "mre_relationship_ref_test",
        "name": "MRE Relationship Ref Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "modify",
                "step_type": "modify_related_entities",
                "order": 0,
                "parent_key": None,
                "action_modify_related_entities": {
                    "object_to_modify": "encounters",
                    "relationship_field_ref": "patients.encounters",
                    "fields_to_modify": [],
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_modify_related_entities"]
    assert action["automation_target_relationship_fields"] == [encounters_rel["id"]]


def test_modify_related_entities_target_relationship_fields_accepts_dotted_ref(
    patch_live_lookups,
):
    patients = load_fixture("objects/patients.json")
    encounters_rel = next(
        f for f in patients["fields"] if f["api_name"] == "encounters"
    )
    spec = {
        "api_name": "mre_dotted_list_test",
        "name": "MRE Dotted List Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "modify",
                "step_type": "modify_related_entities",
                "order": 0,
                "parent_key": None,
                "action_modify_related_entities": {
                    "object_to_modify": "encounters",
                    "automation_target_relationship_fields": ["patients.encounters"],
                    "fields_to_modify": [],
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_modify_related_entities"]
    assert action["automation_target_relationship_fields"] == [encounters_rel["id"]]


def test_modify_related_entities_context_entity_field_dotted_ref_resolves(
    patch_live_lookups,
):
    """Regression: context_entity_field only ran through `_unwrap_id`, so a
    dotted 'object.field' ref (which the `field` concept in `step-types
    concepts` says should work) was sent to the API as a literal string and 400'd
    ("Must be a valid UUID"). Now resolved via `_resolve_field` like
    field_to_modify/related_object_field already were.
    """
    patients = load_fixture("objects/patients.json")
    encounters = load_fixture("objects/encounters.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    attending_provider = next(
        f for f in encounters["fields"] if f["api_name"] == "attending_provider"
    )
    spec = {
        "api_name": "mre_context_field_test",
        "name": "MRE Context Field Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "modify",
                "step_type": "modify_related_entities",
                "order": 0,
                "parent_key": None,
                "action_modify_related_entities": {
                    "object_to_modify": "encounters",
                    "automation_target_relationship_fields": ["patients.encounters"],
                    "fields_to_modify": [
                        {
                            "value_type": "context_entity_value",
                            "field_to_modify": "encounters.attending_provider",
                            "context_entity_field": "patients.mrn",
                        }
                    ],
                },
            }
        ],
    }
    payload = _build(spec)
    field_update = payload["steps"][0]["action_modify_related_entities"][
        "fields_to_modify"
    ][0]
    assert field_update["field_to_modify"] == attending_provider["id"]
    assert field_update["context_entity_field"] == mrn["id"]
    assert field_update["value_type"] == "context_entity_value"


def test_fields_to_modify_items_reach_the_builder_as_given(patch_live_lookups):
    """The typed items keep the keys they were given, nulls included: a
    `value_type: null` still sends `value_type`, and an item with neither key
    still sends `change_type`, as before the items were typed."""
    item = {"field_to_modify": "encounters.attending_provider"}
    spec = {
        "api_name": "mre_as_given",
        "name": "MRE As Given",
        "target_object": "patients",
        "steps": [
            {
                "key": "modify",
                "step_type": "modify_related_entities",
                "order": 0,
                "parent_key": None,
                "action_modify_related_entities": {
                    "object_to_modify": "encounters",
                    "automation_target_relationship_fields": ["patients.encounters"],
                    "fields_to_modify": [{**item, "value_type": None}, item],
                },
            }
        ],
    }
    block = _build(spec)["steps"][0]["action_modify_related_entities"]
    null_given, neither = block["fields_to_modify"]
    assert null_given["value_type"] == "specific_value"
    assert "change_type" not in null_given
    assert neither["change_type"] == "specific_value"
    assert "value_type" not in neither


def test_modify_related_entities_record_source_from_a_variable(patch_live_lookups):
    """Without `record_source`, the server defaults to `related_object_field`
    and 400s for want of a hop (confirmed live 2026-10-06)."""
    spec = {
        "api_name": "mre_record_source_test",
        "name": "MRE Record Source Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "modify",
                "step_type": "modify_related_entities",
                "order": 0,
                "parent_key": None,
                "action_modify_related_entities": {
                    "object_to_modify": "encounters",
                    "automation_target_relationship_fields": [],
                    "record_source": "automation_variable",
                    "record_source_variables": ["visit_record"],
                    "fields_to_modify": [],
                },
            }
        ],
    }
    action = _build(spec)["steps"][0]["action_modify_related_entities"]
    assert action["record_source"] == "automation_variable"
    assert action["record_source_variables"] == ["visit_record"]
    assert action["automation_target_relationship_fields"] == []


def test_call_llm_derives_html_prompt_from_plain_prompt(patch_live_lookups):
    """The Kizen builder UI keeps prompt/html_prompt in sync (same quirk as
    notify_member_via_text's content/html_content) — a plain-prompt-only
    call_llm step runs fine via the API but its rich-text prompt editor
    renders blank without html_prompt. `custom_objects.<field>` is call_llm's
    merge-field namespace token for the automation's own target_object."""
    patients = load_fixture("objects/patients.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    spec = {
        "api_name": "call_llm_html_prompt_test",
        "name": "Call LLM HTML Prompt Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "llm",
                "step_type": "call_llm",
                "order": 0,
                "parent_key": None,
                "action_call_llm": {
                    "model_name": "kizen/pro",
                    "prompt": "Summarize MRN {{ custom_objects.mrn }} for the chart.",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_call_llm"]
    assert action["html_prompt"] == (
        '<p>Summarize MRN <span class="kzn-merge-field" '
        f'data-merge-field-fallback-label="{mrn["display_name"]}" '
        'data-merge-field-relationship="custom_objects.mrn">'
        "{{ custom_objects.mrn }}</span> for the chart.</p>"
    )


@pytest.mark.parametrize(
    ("prompt", "html_prompt", "sent"),
    [
        # Same text: the builder's formatting is kept byte for byte.
        ("custom markup", "<p>custom <b>markup</b></p>", "<p>custom <b>markup</b></p>"),
        # The plain side was edited: the HTML follows it.
        ("plain", "<p>custom <b>markup</b></p>", "<p>plain</p>"),
        # Only HTML: kept.
        (None, "<p>custom <b>markup</b></p>", "<p>custom <b>markup</b></p>"),
        # The plain side was cleared: so is the HTML.
        ("", "<p>custom <b>markup</b></p>", "<p></p>"),
    ],
    ids=["matching", "mismatched", "only-html", "cleared"],
)
def test_call_llm_keeps_html_prompt_only_while_it_matches(
    patch_live_lookups, prompt, html_prompt, sent
):
    block = {"model_name": "kizen/pro", "html_prompt": html_prompt}
    if prompt is not None:
        block["prompt"] = prompt
    action = _build(_one_step_spec("call_llm", block))["steps"][0]["action_call_llm"]
    assert action["html_prompt"] == sent


def test_call_llm_rejects_data_type(patch_live_lookups):
    """Kizen accepts `data_type` on call_llm and drops it (confirmed live
    2026-10-14), so the planner refuses it rather than forwarding a no-op."""
    spec = {
        "api_name": "call_llm_data_type_test",
        "name": "Call LLM Data Type Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "llm",
                "step_type": "call_llm",
                "order": 0,
                "parent_key": None,
                "action_call_llm": {
                    "model_name": "kizen/pro",
                    "prompt": "plain",
                    "data_type": "text",
                },
            }
        ],
    }
    with pytest.raises(PlanError, match="data_type"):
        _build(spec)


def test_call_llm_destinations_resolve_field_ref(patch_live_lookups):
    """call_llm previously ran destinations through plain _normalize_destinations
    (no field_ref resolution) while file_content_extraction used the
    field_ref-resolving path — an inconsistency with no documented reason.
    Both now share _resolve_llm_destinations."""
    patients = load_fixture("objects/patients.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    spec = {
        "api_name": "call_llm_dest_field_ref_test",
        "name": "Call LLM Dest Field Ref Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "llm",
                "step_type": "call_llm",
                "order": 0,
                "parent_key": None,
                "action_call_llm": {
                    "model_name": "kizen/pro",
                    "prompt": "Extract the MRN.",
                    "destinations": [{"field_ref": "patients.mrn"}],
                },
            }
        ],
    }
    payload = _build(spec)
    dest = payload["steps"][0]["action_call_llm"]["destinations"][0]
    assert dest["field"] == mrn["id"]


def test_call_llm_related_object_field_with_explicit_hop(patch_live_lookups):
    """Cross-object write: related_object_field names the destination on the
    related record; relationship_field_ref names the hop on target_object.
    Confirmed live 2026-07-27 that the wire repurposes `field` as the hop —
    not the destination — whenever related_object_field is present."""
    encounters = load_fixture("objects/encounters.json")
    patients = load_fixture("objects/patients.json")
    patient_rel = next(
        f for f in encounters["fields"] if f["api_name"] == "patient_rel"
    )
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    spec = {
        "api_name": "call_llm_related_dest_test",
        "name": "Call LLM Related Dest Test",
        "type": "record_based",
        "target_object": "encounters",
        "steps": [
            {
                "key": "llm",
                "step_type": "call_llm",
                "order": 0,
                "parent_key": None,
                "action_call_llm": {
                    "model_name": "kizen/pro",
                    "prompt": "Extract the patient's MRN from this encounter.",
                    "destinations": [
                        {
                            "related_object_field": "patients.mrn",
                            "relationship_field_ref": "encounters.patient_rel",
                        }
                    ],
                },
            }
        ],
    }
    payload = _build(spec)
    dest = payload["steps"][0]["action_call_llm"]["destinations"][0]
    assert dest["related_object_field"] == mrn["id"]
    assert dest["field"] == patient_rel["id"]


def test_call_llm_related_object_field_hop_via_field_ref(patch_live_lookups):
    """The relationship hop can also be given via the plain field_ref key
    (the wire dialect the builder UI itself produces) instead of the more
    readable relationship_field_ref alias."""
    encounters = load_fixture("objects/encounters.json")
    patients = load_fixture("objects/patients.json")
    patient_rel = next(
        f for f in encounters["fields"] if f["api_name"] == "patient_rel"
    )
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    spec = {
        "api_name": "call_llm_related_dest_field_ref_hop_test",
        "name": "Call LLM Related Dest Field Ref Hop Test",
        "type": "record_based",
        "target_object": "encounters",
        "steps": [
            {
                "key": "llm",
                "step_type": "call_llm",
                "order": 0,
                "parent_key": None,
                "action_call_llm": {
                    "model_name": "kizen/pro",
                    "prompt": "Extract the patient's MRN from this encounter.",
                    "destinations": [
                        {
                            "related_object_field": "patients.mrn",
                            "field_ref": "encounters.patient_rel",
                        }
                    ],
                },
            }
        ],
    }
    payload = _build(spec)
    dest = payload["steps"][0]["action_call_llm"]["destinations"][0]
    assert dest["related_object_field"] == mrn["id"]
    assert dest["field"] == patient_rel["id"]


def test_call_llm_related_object_field_without_hop_raises(patch_live_lookups):
    """No relationship_field_ref, no field_ref/field, and target_object
    (patients) has no relationship field pointing at the destination's
    object (encounters) — must fail clearly instead of sending a bogus
    `field` or letting the server 400 with a confusing message."""
    spec = {
        "api_name": "call_llm_related_dest_no_hop_test",
        "name": "Call LLM Related Dest No Hop Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "llm",
                "step_type": "call_llm",
                "order": 0,
                "parent_key": None,
                "action_call_llm": {
                    "model_name": "kizen/pro",
                    "prompt": "Summarize the most recent encounter.",
                    "destinations": [
                        {"related_object_field": "encounters.clinical_notes"}
                    ],
                },
            }
        ],
    }
    with pytest.raises(PlanError, match="relationship hop"):
        _build(spec)


# ---------------------------------------------------------------------------
# call_llm MCP server, run-as account, turn limit, tool failure policy
# (wire shapes confirmed live 2026-10-27)
# ---------------------------------------------------------------------------

_SERVER_ID = "bde29351-0000-4000-8000-000000000001"
_ACCOUNT_ID = "afa714ac-0000-4000-8000-000000000002"
_TWIN_ID = "afa714ac-0000-4000-8000-000000000003"


@pytest.fixture
def step_pickers(monkeypatch):
    """Serve the call_llm step's two pickers; count the GETs."""
    from kizen_builder.api import automations as api
    from kizen_builder.api import client

    class _Client:
        def __init__(self, cfg):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    calls = {"servers": 0, "accounts": 0}
    lists = {
        "servers": [
            {"id": _SERVER_ID, "name": "Example Tools", "api_name": "example_tools"}
        ],
        "accounts": [
            {"id": _ACCOUNT_ID, "name": "Automation Runner"},
            {"id": _TWIN_ID, "name": "Twin"},
            {"id": "afa714ac-0000-4000-8000-000000000004", "name": "Twin"},
        ],
    }

    def serve(which):
        def fetch(_client):
            calls[which] += 1
            return lists[which]

        return fetch

    monkeypatch.setattr(client, "KizenClient", _Client)
    monkeypatch.setattr(api, "list_mcp_step_options", serve("servers"))
    monkeypatch.setattr(api, "list_run_tools_as_options", serve("accounts"))
    return {"calls": calls, "lists": lists}


def _llm_spec(*blocks: dict) -> dict:
    return {
        "api_name": "call_llm_tools_test",
        "name": "Call LLM Tools Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": f"llm{i}",
                "step_type": "call_llm",
                "order": i,
                "parent_key": f"llm{i - 1}" if i else None,
                "action_call_llm": {"model_name": "kizen/pro", "prompt": "Hi", **b},
            }
            for i, b in enumerate(blocks)
        ],
    }


_TOOL_KEYS = (
    "mcp_server_id",
    "run_tools_as_id",
    "max_sequential_turns",
    "tool_failure_policy",
)


def _tool_keys(payload: dict, i: int = 0) -> tuple:
    block = payload["steps"][i]["action_call_llm"]
    return tuple(block[k] for k in _TOOL_KEYS)


def test_call_llm_omitted_tool_keys_build_to_explicit_defaults(patch_live_lookups):
    """Omitting both ids on a PUT keeps the server and clears the account,
    so the builder always sends the pair, null included."""
    assert _tool_keys(_build(_llm_spec({}))) == (None, None, 25, "never_fail")


def test_call_llm_names_resolve_through_the_step_pickers(
    patch_live_lookups, step_pickers
):
    payload = _build(
        _llm_spec(
            {"mcp_server": "example_tools", "run_tools_as": "Automation Runner"},
            {
                "mcp_server": "example_tools",
                "run_tools_as": "Automation Runner",
                "max_sequential_turns": 10,
                "tool_failure_policy": "never_fail",
            },
        )
    )
    assert _tool_keys(payload, 0) == (_SERVER_ID, _ACCOUNT_ID, 25, "never_fail")
    assert _tool_keys(payload, 1) == (_SERVER_ID, _ACCOUNT_ID, 10, "never_fail")
    assert step_pickers["calls"] == {"servers": 1, "accounts": 1}


def test_call_llm_ids_and_read_objects_need_no_lookup(patch_live_lookups):
    """A UUID or a read's expanded object never reaches a resolver."""
    from kizen_builder.translate import _SHIM_CTX

    for block in (
        {"mcp_server_id": _SERVER_ID, "run_tools_as_id": _ACCOUNT_ID},
        {"mcp_server": _SERVER_ID, "run_tools_as": _ACCOUNT_ID},
        {
            "mcp_server": {"id": _SERVER_ID, "api_name": "example_tools"},
            "run_tools_as": {"id": _ACCOUNT_ID, "name": "Automation Runner"},
        },
    ):
        out = _STEP_BUILDERS["call_llm"](
            {"model_name": "kizen/pro", "html_prompt": "<p>Hi</p>", **block},
            AutomationDef.model_validate(_llm_spec()),
            _SHIM_CTX,
        )
        assert (out["mcp_server_id"], out["run_tools_as_id"]) == (
            _SERVER_ID,
            _ACCOUNT_ID,
        )


@pytest.mark.parametrize(
    "block, message",
    [
        (
            {"mcp_server": "nope", "run_tools_as": "Automation Runner"},
            "MCP server 'nope' isn't one a Call LLM step can attach in "
            "'{env}'. Available: example_tools",
        ),
        (
            {"mcp_server": "example_tools", "run_tools_as": "Nobody"},
            "service account 'Nobody' can't run a Call LLM step's tools in "
            "'{env}'. Available: Automation Runner, Twin, Twin",
        ),
        (
            {"mcp_server": "example_tools", "run_tools_as": "Twin"},
            "service account name 'Twin' matches 2 accounts in '{env}': "
            f"{_TWIN_ID}, afa714ac-0000-4000-8000-000000000004. Use the id instead.",
        ),
        (
            {"mcp_server": "example_tools", "mcp_server_id": _TWIN_ID},
            "set mcp_server or mcp_server_id, not both",
        ),
        (
            {"run_tools_as": "Automation Runner", "run_tools_as_id": _TWIN_ID},
            "set run_tools_as or run_tools_as_id, not both",
        ),
        (
            {"mcp_server": "example_tools"},
            "step 'llm0': mcp_server is set without run_tools_as. Kizen runs an "
            "MCP server's tools as a service account, so set both or neither.",
        ),
        (
            {"run_tools_as_id": _ACCOUNT_ID},
            "step 'llm0': run_tools_as is set without mcp_server. Set both or neither.",
        ),
    ],
    ids=[
        "unknown-server",
        "unknown-account",
        "ambiguous-account",
        "server-twice",
        "account-twice",
        "server-alone",
        "account-alone",
    ],
)
def test_call_llm_tool_reference_errors(
    patch_live_lookups, step_pickers, block, message
):
    env = LiveContext().env
    with pytest.raises(PlanError) as e:
        _build(_llm_spec(block))
    assert message.format(env=env) in str(e.value)


def test_call_llm_both_spellings_agreeing_is_fine(patch_live_lookups, step_pickers):
    payload = _build(
        _llm_spec(
            {
                "mcp_server": "example_tools",
                "mcp_server_id": _SERVER_ID,
                "run_tools_as": {"id": _ACCOUNT_ID},
                "run_tools_as_id": _ACCOUNT_ID,
            }
        )
    )
    assert _tool_keys(payload)[:2] == (_SERVER_ID, _ACCOUNT_ID)


@pytest.mark.parametrize(
    "field, value",
    [
        ("max_sequential_turns", 0),
        ("max_sequential_turns", 32768),
        ("tool_failure_policy", "fail_step"),
    ],
)
def test_call_llm_tool_settings_are_bounded_in_the_spec(field, value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=field):
        AutomationDef.model_validate(_llm_spec({field: value}))


@pytest.fixture
def live_mcp_automation(monkeypatch, patch_live_lookups):
    """The captured call_llm_mcp automation as the live one `update` reads:
    step 0 has a server and account, step 1 has neither."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/call_llm_mcp.raw.json")
    raw["custom_object"]["name"] = "patients"
    monkeypatch.setattr(
        ma, "list_automations", lambda: [{"api_name": raw["api_name"], "id": raw["id"]}]
    )
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _update_spec(raw: dict, *blocks: dict) -> dict:
    spec = _llm_spec(*blocks)
    spec.update(api_name=raw["api_name"], name=raw["name"])
    steps = sorted(raw["steps"], key=lambda s: s["order"])
    for step, live in zip(spec["steps"], steps, strict=True):
        step.update(_live_step_keys(live), id=live["id"])
    return spec


def _live_step_keys(live: dict) -> dict:
    """The step-level keys an update keeps, as the spec would set them, so
    `keeps_live` names a step only for its block."""
    return {k: live[k] for k in _KEPT_STEP_KEYS if live.get(k) is not None}


def _planned(spec: dict) -> tuple[dict, list]:
    (op,) = plan_update_automation(spec).operations
    return op.payload, op.preview.get("keeps_live", [])


def _live_tools(raw: dict) -> tuple:
    block = raw["steps"][0]["action_call_llm"]
    return (block["mcp_server"]["id"], block["run_tools_as"]["id"], 10, "never_fail")


def test_update_omitting_tool_keys_keeps_the_live_ones(live_mcp_automation):
    """Before 2026-10-30 the PUT detached the server and reset the turns."""
    payload, keeps_live = _planned(_update_spec(live_mcp_automation, {}, {}))
    assert _tool_keys(payload, 0) == _live_tools(live_mcp_automation)
    assert _tool_keys(payload, 1) == (None, None, 25, "never_fail")
    assert "llm0" in keeps_live
    assert "llm1" not in keeps_live


@pytest.mark.parametrize("key", ["mcp_server", "run_tools_as"])
def test_update_null_on_either_half_removes_the_pair(live_mcp_automation, key):
    payload, _ = _planned(_update_spec(live_mcp_automation, {key: None}, {}))
    assert _tool_keys(payload, 0) == (None, None, 10, "never_fail")


def test_update_explicit_turns_win_and_the_pair_still_carries(live_mcp_automation):
    spec = _update_spec(live_mcp_automation, {"max_sequential_turns": 30}, {})
    payload, _ = _planned(spec)
    server, account, _, policy = _live_tools(live_mcp_automation)
    assert _tool_keys(payload, 0) == (server, account, 30, policy)


def test_update_explicit_tool_names_win_over_live(live_mcp_automation, step_pickers):
    tools = {"mcp_server": "example_tools", "run_tools_as": "Automation Runner"}
    payload, _ = _planned(_update_spec(live_mcp_automation, tools, {}))
    assert _tool_keys(payload, 0) == (_SERVER_ID, _ACCOUNT_ID, 10, "never_fail")


def test_update_server_without_account_is_still_refused(
    live_mcp_automation, step_pickers
):
    spec = _update_spec(live_mcp_automation, {"mcp_server": "example_tools"}, {})
    with pytest.raises(PlanError, match="mcp_server is set without run_tools_as"):
        plan_update_automation(spec)


def test_update_live_half_pair_carries_neither(live_mcp_automation):
    """Kizen stores a server without an account after a PUT that omits both
    ids, and rejects that pairing on write."""
    live_mcp_automation["steps"][0]["action_call_llm"]["run_tools_as"] = None
    payload, _ = _planned(_update_spec(live_mcp_automation, {}, {}))
    assert _tool_keys(payload, 0)[:2] == (None, None)


def test_update_step_without_an_id_keeps_no_tools(live_mcp_automation):
    spec = _update_spec(live_mcp_automation, {}, {})
    del spec["steps"][0]["id"]
    payload, keeps_live = _planned(spec)
    assert _tool_keys(payload, 0) == (None, None, 25, "never_fail")
    assert "llm0" not in keeps_live


def test_diff_omitting_tool_keys_shows_no_tool_lines(live_mcp_automation):
    diff = diff_automation(_update_spec(live_mcp_automation, {}, {}))["diff"]
    kept = {*_TOOL_KEYS, "merge_field_validation", "is_advanced"}
    assert [d for d in diff if d["path"].rsplit(".", 1)[-1] in kept] == []


def test_update_carries_a_default_prompt_setting_without_naming_the_step(
    live_mcp_automation,
):
    """Kizen stores `error_if_required` when the key is left out, so sending
    it changes nothing, but keeps `diff` from showing it as dropped."""
    payload, keeps_live = _planned(_update_spec(live_mcp_automation, {}, {}))
    block = payload["steps"][1]["action_call_llm"]
    assert block["merge_field_validation"] == "error_if_required"
    assert "llm1" not in keeps_live


def test_update_omitting_call_llm_prompt_settings_keeps_live(live_mcp_automation):
    """Before 2026-10-30 the PUT reset both to error_if_required / false."""
    live = live_mcp_automation["steps"][0]["action_call_llm"]
    live.update(merge_field_validation="blank", is_advanced=True)
    payload, _ = _planned(_update_spec(live_mcp_automation, {}, {}))
    block = payload["steps"][0]["action_call_llm"]
    assert (block["merge_field_validation"], block["is_advanced"]) == ("blank", True)
    explicit = {"merge_field_validation": "error_if_required", "is_advanced": False}
    payload, _ = _planned(_update_spec(live_mcp_automation, explicit, {}))
    block = payload["steps"][0]["action_call_llm"]
    assert (block["merge_field_validation"], block["is_advanced"]) == (
        "error_if_required",
        False,
    )


@pytest.fixture
def live_extraction_automation(monkeypatch, patch_live_lookups):
    """The captured extraction_input_sources automation, its first extraction
    and its transcription step set to `blank` and advanced."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/extraction_input_sources.raw.json")
    for step in raw["steps"]:
        if step["order"] in (1, 2):
            block = step[_block_field_for(step["step_type"])]
            block.update(merge_field_validation="blank", is_advanced=True)
    monkeypatch.setattr(
        ma, "list_automations", lambda: [{"api_name": raw["api_name"], "id": raw["id"]}]
    )
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _extraction_update_spec(raw: dict, **blocks: dict) -> dict:
    steps = {s["order"]: s for s in raw["steps"]}
    var = steps[0]["action_initialize_variable"]["variable"]["name"]
    spec_steps: list[dict] = [
        {
            "key": "v",
            "id": steps[0]["id"],
            "step_type": "initialize_variable",
            "order": 0,
            "action_initialize_variable": {
                "variable": {"name": var, "data_type": "string", "is_array": False},
                "sources": [],
            },
        }
    ]
    for key, order in (("extract", 1), ("transcribe", 2)):
        live = steps[order]
        spec_steps.append(
            {
                **_live_step_keys(live),
                "key": key,
                "id": live["id"],
                "step_type": live["step_type"],
                "order": order,
                "parent_key": spec_steps[-1]["key"],
                _block_field_for(live["step_type"]): {
                    "model_name": live[_block_field_for(live["step_type"])][
                        "model_name"
                    ],
                    "prompt": "Summarize the file.",
                    "input_value_source": {
                        "type": "automation_variable",
                        "variable": var,
                    },
                    **blocks.get(key, {}),
                },
            }
        )
    return {
        "api_name": raw["api_name"],
        "name": raw["name"],
        "type": "record_based",
        "target_object": "patients",
        "steps": spec_steps,
    }


def _prompt_settings(payload: dict) -> dict[str, tuple]:
    out = {}
    for step in payload["steps"]:
        if step["key"] in ("extract", "transcribe"):
            block = step[_block_field_for(step["type"])]
            out[step["key"]] = (
                block.get("merge_field_validation"),
                block.get("is_advanced"),
            )
    return out


def test_update_omitting_extraction_prompt_settings_keeps_live(
    live_extraction_automation,
):
    payload, keeps_live = _planned(_extraction_update_spec(live_extraction_automation))
    assert _prompt_settings(payload) == {
        "extract": ("blank", True),
        "transcribe": ("blank", True),
    }
    assert {"extract", "transcribe"} <= set(keeps_live)


def test_update_explicit_extraction_prompt_settings_win(live_extraction_automation):
    explicit = {"merge_field_validation": "error_if_required", "is_advanced": False}
    spec = _extraction_update_spec(
        live_extraction_automation, extract=explicit, transcribe=explicit
    )
    payload, keeps_live = _planned(spec)
    assert _prompt_settings(payload) == {
        "extract": ("error_if_required", False),
        "transcribe": ("error_if_required", False),
    }
    assert not {"extract", "transcribe"} & set(keeps_live)


def _set_live_return_variable(raw: dict) -> None:
    (step,) = [s for s in raw["steps"] if s["order"] == 0]
    step["action_initialize_variable"]["variable"]["is_return_variable"] = True


def _return_variable(payload: dict) -> object:
    variable = payload["steps"][0]["action_initialize_variable"]["variable"]
    return variable.get("is_return_variable")


def test_update_keeps_a_live_return_variable(live_extraction_automation):
    """Variables are rebuilt on every PUT, so before 2026-11-25 an update
    reset a live `true` to false, ids or not."""
    _set_live_return_variable(live_extraction_automation)
    payload, keeps_live = _planned(_extraction_update_spec(live_extraction_automation))
    assert _return_variable(payload) is True
    assert "v" in keeps_live


def test_update_step_without_an_id_keeps_no_return_variable(
    live_extraction_automation,
):
    _set_live_return_variable(live_extraction_automation)
    spec = _extraction_update_spec(live_extraction_automation)
    del spec["steps"][0]["id"]
    payload, keeps_live = _planned(spec)
    assert _return_variable(payload) is None
    assert "v" not in keeps_live


def test_explicit_return_variable_false_wins():
    """The spec model has no field for it (API-only), so an explicit value
    reaches the built block only from a wire-shaped one."""
    from kizen_builder.models.spec import AutomationStepDef
    from kizen_builder.tools.planners.automations import _kept_return_variable

    variable = {"name": "v", "data_type": "string"}
    spec = AutomationStepDef.model_validate(
        {
            "key": "v",
            "step_type": "initialize_variable",
            "order": 0,
            "action_initialize_variable": {"variable": variable},
        }
    )
    live = {"action_initialize_variable": {"variable": {"is_return_variable": True}}}

    def kept(**extra: object) -> bool:
        built = {"action_initialize_variable": {"variable": {**variable, **extra}}}
        return _kept_return_variable(spec, built, live)[2]

    assert kept()
    assert not kept(is_return_variable=False)


def test_diff_unchanged_spec_shows_no_return_variable_change(
    live_extraction_automation,
):
    """Every read carries `is_return_variable: false` since 2026-11-23; a
    spec can't, and that used to diff as a removal."""
    (step,) = [s for s in live_extraction_automation["steps"] if s["order"] == 0]
    step["action_initialize_variable"]["variable"]["is_return_variable"] = False
    for v in live_extraction_automation.get("variables") or []:
        v["is_return_variable"] = False
    diff = diff_automation(_extraction_update_spec(live_extraction_automation))["diff"]
    assert [d for d in diff if "is_return_variable" in d["path"]] == []
    _set_live_return_variable(live_extraction_automation)
    diff = diff_automation(_extraction_update_spec(live_extraction_automation))["diff"]
    assert [d for d in diff if "is_return_variable" in d["path"]] == []


def test_llm_decision_fallback_app_is_sent_as_its_id():
    """The app reads expanded with obfuscated secrets."""
    from kizen_builder.tools.planners.automations import _normalize_llm_decision

    app = {
        "id": "0b6f8f53-6f0e-4c39-9d5a-3f1c2a7e9b10",
        "plugin_app_api_name": "openai",
        "plugin_app_name": "OpenAI",
        "disabled": False,
        "secrets": [{"name": "api_key", "value": "sk-****"}],
    }
    block = _normalize_llm_decision(
        {
            "model_name": "kizen/pro",
            "prompt": "Is this urgent?",
            "fallback_model_name": "openai/gpt-5.4-mini",
            "fallback_business_plugin_app": app,
            "is_model_deprecated": False,
        }
    )
    assert block == {
        "model_name": "kizen/pro",
        "prompt": "Is this urgent?",
        "fallback_model_name": "openai/gpt-5.4-mini",
        "fallback_business_plugin_app_id": app["id"],
    }


def _data_types(payload: dict) -> dict[str, str]:
    return {
        step["key"]: step[_block_field_for(step["type"])]["data_type"]
        for step in payload["steps"]
        if step["key"] in ("extract", "transcribe")
    }


def test_llm_file_steps_send_the_builders_data_type(live_extraction_automation):
    payload = _build(_extraction_update_spec(live_extraction_automation))
    assert _data_types(payload) == {"extract": "image", "transcribe": "audio"}


def test_update_rewrites_a_doc_extraction_and_diff_shows_it(
    live_extraction_automation,
):
    """A step saved as 'doc' fails when it runs (confirmed live 2026-11-25)."""
    (extract,) = [s for s in live_extraction_automation["steps"] if s["order"] == 1]
    extract["action_file_content_extraction"]["data_type"] = "doc"
    spec = _extraction_update_spec(live_extraction_automation)
    payload, _ = _planned(spec)
    assert _data_types(payload) == {"extract": "image", "transcribe": "audio"}
    lines = [
        (d["before"], d["after"])
        for d in diff_automation(spec)["diff"]
        if d["path"].endswith(".data_type")
    ]
    assert lines == [("doc", "image")]


def test_diff_of_ui_saved_data_types_shows_no_data_type_line(
    live_extraction_automation,
):
    diff = diff_automation(_extraction_update_spec(live_extraction_automation))
    assert [d for d in diff["diff"] if d["path"].endswith(".data_type")] == []


@pytest.fixture
def live_llm_decision(monkeypatch, patch_live_lookups):
    """The kitchen-sink automation, whose first llm_decision condition is set
    to `blank` live."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/kitchen_sink_triggers.raw.json")
    monkeypatch.setattr(
        ma, "list_automations", lambda: [{"api_name": raw["api_name"], "id": raw["id"]}]
    )
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _llm_decision_spec(raw: dict, **decision: object) -> dict:
    (live,) = [
        s
        for s in raw["steps"]
        if s["step_type"] == "condition"
        and s["step_condition"]["llm_decision"]
        and s["step_condition"]["llm_decision"]["merge_field_validation"] == "blank"
    ]
    return {
        "api_name": raw["api_name"],
        "name": raw["name"],
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                **_live_step_keys(live),
                "key": "decide",
                "id": live["id"],
                "step_type": "condition",
                "order": 0,
                "step_condition": {
                    "type": "llm_decision",
                    "llm_decision": {
                        "model_name": "kizen/pro",
                        "prompt": "Is this urgent?",
                        **decision,
                    },
                },
            }
        ],
    }


def _decision(payload: dict) -> dict:
    return payload["steps"][0]["step_condition"]["llm_decision"]


def test_update_omitting_llm_decision_merge_validation_keeps_live(live_llm_decision):
    payload, keeps_live = _planned(_llm_decision_spec(live_llm_decision))
    assert _decision(payload)["merge_field_validation"] == "blank"
    assert "decide" in keeps_live


def test_update_explicit_llm_decision_merge_validation_wins(live_llm_decision):
    spec = _llm_decision_spec(
        live_llm_decision, merge_field_validation="error_if_required"
    )
    payload, keeps_live = _planned(spec)
    assert _decision(payload)["merge_field_validation"] == "error_if_required"
    assert "decide" not in keeps_live


def test_update_llm_decision_over_a_live_filter_condition_keeps_nothing(
    live_llm_decision,
):
    spec = _llm_decision_spec(live_llm_decision)
    (live,) = [
        s for s in live_llm_decision["steps"] if s["id"] == spec["steps"][0]["id"]
    ]
    live["step_condition"]["type"] = "custom_filter"
    payload, keeps_live = _planned(spec)
    assert "merge_field_validation" not in _decision(payload)
    assert "decide" not in keeps_live


def test_steps_edit_call_llm_names_the_server_by_api_name(
    patch_live_lookups, step_pickers
):
    from kizen_builder.tools.automations import normalize_step_patch

    patch = {
        "action_call_llm": {
            "model_name": "kizen/pro",
            "html_prompt": "<p>Hi</p>",
            "mcp_server": "example_tools",
            "run_tools_as": "Automation Runner",
            "max_sequential_turns": 10,
        }
    }
    out = normalize_step_patch(patch, "llm", "call_llm", _LIVE_PAYLOAD, "patients")
    block = out["action_call_llm"]
    assert tuple(block[k] for k in _TOOL_KEYS) == (
        _SERVER_ID,
        _ACCOUNT_ID,
        10,
        "never_fail",
    )


_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "deleted": {"anyOf": [{"type": "boolean"}, {"type": "null"}], "default": None},
    },
    "required": ["id"],
    "additionalProperties": False,
}
_ONE_DESTINATION = [{"field": "66666666-6666-4666-8666-666666666666"}]
_TWO_DESTINATIONS = [
    *_ONE_DESTINATION,
    {"field": "77777777-7777-4777-8777-777777777777"},
]
_AI_STEP_TYPES = ["call_llm", "file_content_extraction", "audio_transcription"]


def _schema_spec(step_type: str, **block) -> dict:
    spec = _llm_spec({})
    (step,) = spec["steps"]
    del step["action_call_llm"]
    step["step_type"] = step_type
    step[f"action_{step_type}"] = {
        "model_name": "kizen/pro",
        "prompt": "Hi",
        "destinations": _ONE_DESTINATION,
        **({} if step_type == "call_llm" else {"input_field_id": _KIZEN_AI}),
        **block,
    }
    return spec


@pytest.mark.parametrize("step_type", _AI_STEP_TYPES)
def test_ai_step_output_format_is_sent_as_given(patch_live_lookups, step_type):
    def block(**kw):
        payload = _build(_schema_spec(step_type, **kw))
        return payload["steps"][0][f"action_{step_type}"]

    assert block(output_format=_SCHEMA)["output_format"] == _SCHEMA
    assert block(output_format=None)["output_format"] is None
    assert "output_format" not in block()


@pytest.mark.parametrize("step_type", _AI_STEP_TYPES)
@pytest.mark.parametrize(
    "block, message",
    [
        ({"output_format": {}}, "output_format is empty"),
        ({"output_format": _SCHEMA, "destinations": []}, "this one has 0"),
        (
            {
                "output_format": _SCHEMA,
                "destinations": _TWO_DESTINATIONS,
                "is_advanced": True,
            },
            "this one has 2",
        ),
        (
            {"output_format": _SCHEMA, "destinations": _TWO_DESTINATIONS},
            "this one has 2",
        ),
    ],
    ids=["empty", "no-destination", "two-destinations", "two-not-advanced"],
)
def test_ai_step_output_format_refusals(patch_live_lookups, step_type, block, message):
    with pytest.raises(PlanError, match=f"step 'llm0': .*{message}"):
        _build(_schema_spec(step_type, **block))


def test_ai_step_output_format_as_a_string_is_refused(patch_live_lookups):
    from kizen_builder.tools.automations import normalize_step_patch

    spec = _schema_spec("call_llm", output_format=json.dumps(_SCHEMA))
    with pytest.raises(PlanError, match="step 'llm0' action_call_llm.output_format"):
        plan_create_automation(spec)
    patch = {"action_call_llm": spec["steps"][0]["action_call_llm"]}
    with pytest.raises(PlanError, match="step 's': output_format must be a JSON"):
        normalize_step_patch(patch, "s", "call_llm", _LIVE_PAYLOAD, "patients")


def _set_live_schema(raw: dict) -> dict:
    raw["steps"][0]["action_call_llm"]["output_format"] = _SCHEMA
    return raw


def test_live_output_format_is_translated_and_an_unset_one_left_out(
    live_mcp_automation,
):
    steps = live_to_payload(_set_live_schema(live_mcp_automation))["steps"]
    assert steps[0]["action_call_llm"]["output_format"] == _SCHEMA
    assert "output_format" not in steps[1]["action_call_llm"]


@pytest.mark.parametrize("name", ["id", "created", "stats", "has_error", "step_error"])
def test_semantic_diff_compares_an_output_format_whole(live_mcp_automation, name):
    """The walk drops these keys everywhere else as volatile."""
    before = _set_live_schema(live_mcp_automation)
    schema = {**_SCHEMA, "properties": {name: {"type": "string"}, "x": {"enum": [1]}}}
    before["steps"][0]["action_call_llm"]["output_format"] = schema
    after = copy.deepcopy(before)
    block = after["steps"][0]["action_call_llm"]
    block["output_format"] = dict(reversed(schema.items()))
    assert semantic_diff(before, after) == []
    block["output_format"]["properties"] = {"x": {"enum": [1]}}
    ((path, _, gone),) = semantic_diff(before, after)
    assert path.endswith(f"output_format.properties.{name}")
    assert gone == "<absent>"


def test_update_omitting_output_format_keeps_live(live_mcp_automation):
    # The tool keys are set, so only the schema can name the step.
    set_keys = {
        "mcp_server": None,
        "max_sequential_turns": 10,
        "tool_failure_policy": "never_fail",
        "is_advanced": False,
        "destinations": _ONE_DESTINATION,
    }
    spec = _update_spec(_set_live_schema(live_mcp_automation), set_keys, {})
    payload, keeps_live = _planned(spec)
    assert payload["steps"][0]["action_call_llm"]["output_format"] == _SCHEMA
    assert "output_format" not in payload["steps"][1]["action_call_llm"]
    assert "llm0" in keeps_live
    spec["steps"][0]["action_call_llm"]["output_format"] = None
    payload, keeps_live = _planned(spec)
    assert payload["steps"][0]["action_call_llm"]["output_format"] is None
    assert "llm0" not in keeps_live


def test_update_checks_a_kept_output_format_against_the_specs_destinations(
    live_mcp_automation,
):
    two = {"destinations": _TWO_DESTINATIONS, "is_advanced": True}
    spec = _update_spec(_set_live_schema(live_mcp_automation), two, {})
    with pytest.raises(PlanError, match="step 'llm0': the live step has an output"):
        plan_update_automation(spec)
    with pytest.raises(PlanError, match="step 'llm0': the live step has an output"):
        diff_automation(spec)


def test_diff_output_format(live_mcp_automation):
    def lines(*blocks: dict) -> list[tuple]:
        blocks = tuple({"destinations": _ONE_DESTINATION, **b} for b in blocks)
        diff = diff_automation(_update_spec(live_mcp_automation, *blocks))["diff"]
        return [(d["before"], d["after"]) for d in diff if "output_format" in d["path"]]

    _set_live_schema(live_mcp_automation)
    reordered = dict(reversed(_SCHEMA.items()))
    assert lines({"output_format": reordered}, {"output_format": None}) == []
    assert lines({}, {"output_format": _SCHEMA}) == [(None, _SCHEMA)]
    assert lines({"output_format": None}, {}) == [(_SCHEMA, None)]


def test_steps_edit_keeps_a_left_out_output_format(patch_live_lookups):
    from kizen_builder.tools.automations import normalize_step_patch

    live = {"destinations": _ONE_DESTINATION, "output_format": _SCHEMA}
    payload = {
        **_LIVE_PAYLOAD,
        "steps": [{"key": "s", "type": "call_llm", "action_call_llm": live}],
    }

    def edited(**block) -> dict:
        patch = {
            "action_call_llm": {
                "model_name": "kizen/pro",
                "prompt": "Hi",
                "destinations": _ONE_DESTINATION,
                **block,
            }
        }
        out = normalize_step_patch(patch, "s", "call_llm", payload, "patients")
        return out["action_call_llm"]

    assert edited()["output_format"] == _SCHEMA
    assert edited(output_format=None)["output_format"] is None
    with pytest.raises(PlanError, match="step 's': the live step has an output"):
        edited(destinations=[])
    with pytest.raises(PlanError, match="step 's': a step with an output_format"):
        edited(destinations=[], output_format=_SCHEMA)


_KIZEN_AI = "145fa07b-ffe0-49cb-89af-8f126a0a2f13"
_OPEN_AI = "a004c895-b827-4432-8b70-b7f6ade0cb84"


def _serve_llm_catalog(monkeypatch, drop=(), deprecated=None, **plugin_app_ids):
    """Serve the captured LLM catalog, minus the providers in ``drop``, with
    each model in ``deprecated`` flagged and given that suggested_replacement,
    and with each named provider's plugin_app id replaced (None drops its
    plugin_app). Returns the GET log."""
    import copy

    from kizen_builder.api import automations as api

    meta = copy.deepcopy(_llm_catalog(deprecated or {}))
    details = meta["llm"]["provider_model_details"]
    details[:] = [d for d in details if d["provider_name"] not in drop]
    for provider, bpa_id in plugin_app_ids.items():
        row = next(d for d in details if d["provider_name"] == provider)
        if bpa_id is None:
            row["plugin_app"] = None
        else:
            row["plugin_app"]["id"] = bpa_id
    calls: list[object] = []

    def get_metadata(client):
        calls.append(client)
        return meta

    monkeypatch.setattr(api, "get_metadata", get_metadata)
    return calls


def _every_llm_surface_spec(model_name: str = "kizen/pro") -> dict:
    llm = {"model_name": model_name, "prompt": "Hi"}
    file_llm = {**llm, "input_field_id": "00000000-0000-4000-8000-0000000f11e0"}
    return {
        "api_name": "llm_surfaces",
        "name": "LLM Surfaces",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {"key": "call", "step_type": "call_llm", "order": 0,
             "action_call_llm": llm},
            {"key": "extract", "step_type": "file_content_extraction", "order": 1,
             "parent_key": "call", "action_file_content_extraction": file_llm},
            {"key": "transcribe", "step_type": "audio_transcription", "order": 2,
             "parent_key": "extract", "action_audio_transcription": file_llm},
            {"key": "decide", "step_type": "condition", "order": 3,
             "parent_key": "transcribe",
             "step_condition": {"type": "llm_decision", "llm_decision": llm}},
        ],
    }  # fmt: skip


def _llm_plugin_app_ids(payload: dict) -> list:
    blocks = [
        s.get("action_call_llm")
        or s.get("action_file_content_extraction")
        or s.get("action_audio_transcription")
        or s["step_condition"]["llm_decision"]
        for s in payload["steps"]
    ]
    return [b.get("business_plugin_app_id") for b in blocks]


def test_every_llm_surface_fills_the_kizen_ai_app_from_one_get(
    patch_live_lookups, monkeypatch
):
    gets = _serve_llm_catalog(monkeypatch)
    payload = _build(_every_llm_surface_spec())
    assert _llm_plugin_app_ids(payload) == [_KIZEN_AI] * 4
    assert len(gets) == 1


def test_another_providers_model_fills_its_own_app(patch_live_lookups):
    payload = _build(_every_llm_surface_spec("openai/gpt-5.4-nano"))
    assert _llm_plugin_app_ids(payload) == [_OPEN_AI] * 4


def test_a_plugin_app_id_that_matches_its_model_is_kept(patch_live_lookups):
    payload = _build(_llm_spec({"business_plugin_app_id": _KIZEN_AI}))
    assert payload["steps"][0]["action_call_llm"]["business_plugin_app_id"] == (
        _KIZEN_AI
    )


def test_a_plugin_app_id_outside_the_catalog_passes_through(patch_live_lookups):
    """The server judges an id the catalog doesn't list."""
    other = "8127ac02-a10a-4471-9d40-480bf50e3be7"
    payload = _build(_llm_spec({"business_plugin_app_id": other}))
    assert payload["steps"][0]["action_call_llm"]["business_plugin_app_id"] == other


def test_another_providers_plugin_app_id_is_refused(patch_live_lookups):
    """The write stores kizen/pro with the OpenAI install, so the plan stops it."""
    with pytest.raises(PlanError) as e:
        _build(_llm_spec({"business_plugin_app_id": _OPEN_AI}))
    assert str(e.value) == (
        f"step 'llm0': business_plugin_app_id {_OPEN_AI} is open_ai's, but "
        "kizen/pro is a kizen model. Leave business_plugin_app_id out and the "
        "CLI uses this business's own."
    )


def test_a_model_outside_the_catalog_is_refused(patch_live_lookups):
    env = LiveContext().env
    with pytest.raises(PlanError) as e:
        _build(_llm_spec({"model_name": "kizen/nope"}))
    assert str(e.value) == (
        f"step 'llm0': model 'kizen/nope' isn't enabled in '{env}'. Run kizen "
        "automations llm-models for the models this business can use."
    )


@pytest.mark.parametrize(
    "catalog",
    [{"drop": ("kizen",)}, {"kizen": None}],
    ids=["no-kizen-row", "no-plugin-app"],
)
def test_a_missing_kizen_ai_app_is_refused(patch_live_lookups, monkeypatch, catalog):
    env = LiveContext().env
    _serve_llm_catalog(monkeypatch, **catalog)
    with pytest.raises(PlanError) as e:
        _build(_llm_spec({}))
    assert str(e.value) == (
        f"step 'llm0': 'kizen/pro' needs the Kizen AI app, which isn't installed "
        f"in '{env}'. Install Kizen AI from the business's plugin settings, then "
        "plan again."
    )


def test_a_missing_provider_app_names_the_provider(patch_live_lookups, monkeypatch):
    """With no plugin_app the catalog has no display name, so the key is shown."""
    env = LiveContext().env
    _serve_llm_catalog(monkeypatch, open_ai=None)
    with pytest.raises(PlanError) as e:
        _build(_llm_spec({"model_name": "openai/gpt-5.4-nano"}))
    assert str(e.value) == (
        f"step 'llm0': 'openai/gpt-5.4-nano' needs the open_ai app, which isn't "
        f"installed in '{env}'. Install open_ai from the business's plugin "
        "settings, then plan again."
    )


def test_a_plan_without_llm_steps_reads_no_catalog(patch_live_lookups, monkeypatch):
    gets = _serve_llm_catalog(monkeypatch)
    _build(
        {
            "api_name": "no_llm",
            "name": "No LLM",
            "type": "record_based",
            "target_object": "patients",
            "steps": [
                {
                    "key": "check",
                    "step_type": "condition",
                    "order": 0,
                    "step_condition": {"filter_config": NAME_IS_X},
                }
            ],
        }
    )
    assert gets == []


def _llm_catalog(deprecated: dict) -> dict:
    """The captured LLM catalog with each model in ``deprecated`` flagged and
    given that suggested_replacement."""
    meta = copy.deepcopy(load_fixture("automations/llm_metadata.json"))
    for provider in meta["llm"]["provider_model_details"]:
        for model in provider["models"]:
            if model["model_value"] in deprecated:
                model["is_deprecated"] = True
                model["suggested_replacement"] = deprecated[model["model_value"]]
    return meta


@pytest.mark.parametrize(
    "replacement, fix",
    [
        ("kizen/lite", "Use kizen/lite instead."),
        (None, "Pick a current model from kizen automations llm-models."),
    ],
)
def test_a_deprecated_model_is_refused_and_names_its_replacement(
    patch_live_lookups, monkeypatch, replacement, fix
):
    from kizen_builder.tools.automations import build_wire_step, normalize_step_patch

    _serve_llm_catalog(monkeypatch, deprecated={"kizen/pro": replacement})
    message = (
        "kizen/pro is deprecated, and Kizen refuses to save a step that uses it. " + fix
    )
    with pytest.raises(PlanError) as e:
        _build(_llm_spec({}))
    assert str(e.value) == f"step 'llm0': {message}"
    decision = {
        "type": "llm_decision",
        "llm_decision": {"model_name": "kizen/pro", "prompt": "Hi"},
    }
    with pytest.raises(PlanError, match=re.escape(message)):
        build_wire_step(
            {"step_type": "condition", "step_condition": decision},
            _LIVE_PAYLOAD,
            "patients",
        )
    with pytest.raises(PlanError, match=re.escape(message)):
        normalize_step_patch(
            {"action_call_llm": {"model_name": "kizen/pro", "prompt": "Hi"}},
            "edited",
            "call_llm",
            _LIVE_PAYLOAD,
            "patients",
        )


def test_diff_warns_on_a_deprecated_model_once(live_extraction_automation, monkeypatch):
    """The live step reads deprecated too, but the catalog's message, which
    names the replacement, is the only one."""
    _serve_llm_catalog(monkeypatch, deprecated={"kizen/lite": "kizen/pro"})
    extract = next(s for s in live_extraction_automation["steps"] if s["order"] == 1)
    extract["action_file_content_extraction"]["is_model_deprecated"] = True
    spec = _extraction_update_spec(live_extraction_automation)
    with pytest.raises(PlanError, match="kizen/lite is deprecated"):
        plan_update_automation(spec)
    assert diff_automation(spec)["warnings"] == [
        "step 'extract': kizen/lite is deprecated, and Kizen refuses to save a "
        "step that uses it. Use kizen/pro instead."
    ]


_LIVE_DEPRECATED_WARNING = (
    "step 'extract' uses kizen/lite, which Kizen has deprecated. Kizen refuses "
    "to save a step on a deprecated model, so change its model_name "
    "(kizen automations llm-models lists the current ones)."
)


def test_update_and_diff_warn_on_a_live_step_left_on_a_deprecated_model(
    live_extraction_automation,
):
    """The catalog doesn't flag the model, so only the live read says so."""
    extract = next(s for s in live_extraction_automation["steps"] if s["order"] == 1)
    extract["action_file_content_extraction"]["is_model_deprecated"] = True
    spec = _extraction_update_spec(live_extraction_automation)
    (op,) = plan_update_automation(spec).operations
    assert op.preview["warnings"] == [_LIVE_DEPRECATED_WARNING]
    assert diff_automation(spec)["warnings"] == [_LIVE_DEPRECATED_WARNING]
    replaced = _extraction_update_spec(
        live_extraction_automation, extract={"model_name": "kizen/pro"}
    )
    assert "warnings" not in diff_automation(replaced)


def test_steps_add_and_edit_fill_the_kizen_ai_app(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step, normalize_step_patch

    block = {"model_name": "kizen/lite", "html_prompt": "<p>Hi</p>"}
    added = build_wire_step(
        {"step_type": "call_llm", "action_call_llm": block}, _LIVE_PAYLOAD, "patients"
    )
    edited = normalize_step_patch(
        {"action_call_llm": dict(block)}, "llm", "call_llm", _LIVE_PAYLOAD, "patients"
    )
    for step in (added, edited):
        assert step["action_call_llm"]["business_plugin_app_id"] == _KIZEN_AI


_FALLBACK = "openai/gpt-5.4-nano"
_FALLBACK_KEYS = ("fallback_model_name", "fallback_business_plugin_app_id")
_EXPANDED_OPEN_AI = {
    "id": _OPEN_AI,
    "plugin_app_api_name": "open_ai",
    "secrets": [{"name": "api_key", "value": "sk-****"}],
}


def _llm_blocks(payload: dict) -> list[dict]:
    return [
        s["step_condition"]["llm_decision"]
        if s["type"] == "condition"
        else s[_block_field_for(s["type"])]
        for s in payload["steps"]
    ]


def _fallbacks(payload: dict) -> list[tuple]:
    """Each step's sent fallback pair, "-" for a key that isn't sent."""
    return [tuple(b.get(k, "-") for k in _FALLBACK_KEYS) for b in _llm_blocks(payload)]


def _with_llm_keys(spec: dict, **keys) -> dict:
    spec = copy.deepcopy(spec)
    for step in spec["steps"]:
        if step["step_type"] == "condition":
            step["step_condition"]["llm_decision"].update(keys)
        else:
            step[_block_field_for(step["step_type"])].update(keys)
    return spec


def test_every_llm_surface_sends_a_fallback_with_its_app(patch_live_lookups):
    spec = _with_llm_keys(_every_llm_surface_spec(), fallback_model_name=_FALLBACK)
    # The fixture's steps share one block, so give this one its own.
    transcribe = dict(spec["steps"][2]["action_audio_transcription"])
    spec["steps"][2]["action_audio_transcription"] = transcribe
    transcribe["fallback_model_name"] = "kizen/transcribe"
    pair = (_FALLBACK, _OPEN_AI)
    # Kizen stores no app for a Kizen AI fallback.
    audio = ("kizen/transcribe", "-")
    assert _fallbacks(_build(spec)) == [pair, pair, audio, pair]
    spec = _with_llm_keys(spec, fallback_model_name=None)
    assert _fallbacks(_build(spec)) == [(None, None)] * 4
    assert _fallbacks(_build(_every_llm_surface_spec())) == [("-", "-")] * 4


@pytest.mark.parametrize(
    "keys, message",
    [
        ({"fallback_model_name": "kizen/pro"}, "the step's own model_name"),
        ({"fallback_model_name": "kizen/nope"}, "'kizen/nope' isn't enabled"),
        (
            {
                "fallback_model_name": "openai/nope",
                "fallback_business_plugin_app_id": _OPEN_AI,
            },
            "'openai/nope' isn't enabled",
        ),
        ({"fallback_model_name": "kizen/transcribe"}, "can't run this step"),
        (
            {
                "fallback_model_name": _FALLBACK,
                "fallback_business_plugin_app_id": _KIZEN_AI,
            },
            "is kizen's, but openai/gpt-5.4-nano is a open_ai model",
        ),
        (
            {"fallback_business_plugin_app_id": _KIZEN_AI},
            "needs fallback_model_name",
        ),
    ],
    ids=["primary", "unlisted", "unlisted-with-app", "unsupported", "app", "app-only"],
)
def test_fallback_refusals_name_the_step(patch_live_lookups, keys, message):
    with pytest.raises(PlanError, match=f"step 'llm0'.*{re.escape(message)}"):
        _build(_llm_spec(keys))
    decision = _every_llm_surface_spec()
    decision["steps"] = [{**decision["steps"][3], "parent_key": None}]
    with pytest.raises(PlanError, match=f"step 'decide'.*{re.escape(message)}"):
        _build(_with_llm_keys(decision, **keys))


def _set_live_fallback(raw: dict, name: str = _FALLBACK, app=_EXPANDED_OPEN_AI):
    for step in raw["steps"]:
        llm = step.get("action_call_llm") or (step.get("step_condition") or {}).get(
            "llm_decision"
        )
        if llm:
            llm.update(fallback_model_name=name, fallback_business_plugin_app=app)
    return raw


def test_a_deprecated_fallback_is_refused_and_diff_warns(
    live_mcp_automation, monkeypatch
):
    _serve_llm_catalog(monkeypatch, deprecated={_FALLBACK: "kizen/lite"})
    spec = _update_spec(live_mcp_automation, {"fallback_model_name": _FALLBACK}, {})
    message = (
        f"step 'llm0' fallback_model_name: {_FALLBACK} is deprecated. "
        "Use kizen/lite instead."
    )
    with pytest.raises(PlanError, match=re.escape(message)):
        plan_update_automation(spec)
    assert diff_automation(spec)["warnings"] == [message]


def _fallback_diff(spec: dict) -> list[tuple]:
    return [
        (d["path"].rsplit(".", 1)[1], d["before"], d["after"])
        for d in diff_automation(spec)["diff"]
        if "fallback" in d["path"]
    ]


@pytest.mark.parametrize("surface", ["call_llm", "llm_decision"])
def test_update_and_diff_handle_a_live_fallback(request, surface):
    if surface == "call_llm":
        raw = _set_live_fallback(request.getfixturevalue("live_mcp_automation"))
        spec, key = _update_spec(raw, {}, {}), "llm0"
        for step in raw["steps"]:
            step["action_call_llm"]["model_name"] = "kizen/lite"
    else:
        raw = _set_live_fallback(request.getfixturevalue("live_llm_decision"))
        spec, key = _llm_decision_spec(raw, merge_field_validation="blank"), "decide"
        for step in raw["steps"]:
            if decision := (step.get("step_condition") or {}).get("llm_decision"):
                decision["model_name"] = "kizen/lite"

    def with_keys(**keys) -> dict:
        out = _with_llm_keys(spec, **keys)
        out["steps"][1:] = spec["steps"][1:]
        return out

    # Left out: kept, so not sent, and the dry run says so.
    payload, keeps_live = _planned(spec)
    assert _fallbacks(payload)[0] == ("-", "-")
    assert key in keeps_live
    assert _fallback_diff(spec) == []

    removed = [
        ("fallback_business_plugin_app_id", _OPEN_AI, None),
        ("fallback_model_name", _FALLBACK, None),
    ]
    null = with_keys(fallback_model_name=None)
    assert _fallbacks(_planned(null)[0])[0] == (None, None)
    assert _fallback_diff(null) == removed

    # The primary becomes the live fallback.
    same = with_keys(model_name=_FALLBACK)
    (op,) = plan_update_automation(same).operations
    assert _fallbacks(op.payload)[0] == (None, None)
    (warning,) = [w for w in op.preview["warnings"] if "fallback" in w]
    assert warning.startswith(f"step '{key}': its new model, {_FALLBACK}, is also")
    assert _fallback_diff(same) == removed
    assert warning in diff_automation(same)["warnings"]


def test_a_kizen_ai_fallback_set_again_is_no_change(live_mcp_automation):
    """Its app reads back null (confirmed live 2026-12-22)."""
    raw = _set_live_fallback(live_mcp_automation, "kizen/lite", None)
    for step in raw["steps"]:
        step["action_call_llm"]["model_name"] = "kizen/pro"
    keys = {"fallback_model_name": "kizen/lite"}
    app = {"fallback_business_plugin_app_id": _KIZEN_AI}
    spec = _update_spec(raw, keys, {**keys, **app})
    assert _fallback_diff(spec) == []
    assert _fallbacks(_planned(spec)[0]) == [("-", "-")] * 2


def test_an_unset_live_fallback_is_left_out_of_the_payload(live_mcp_automation):
    raw = _set_live_fallback(live_mcp_automation, None, None)
    assert _fallbacks(live_to_payload(raw)) == [("-", "-")] * 2


@pytest.mark.parametrize("step_type", ["call_llm", "condition"])
def test_steps_edit_and_a_live_fallback(patch_live_lookups, monkeypatch, step_type):
    """The live fallback is deprecated, which matters only to a new one."""
    from kizen_builder.tools.automations import normalize_step_patch

    _serve_llm_catalog(monkeypatch, deprecated={_FALLBACK: None})
    field = _block_field_for(step_type)
    pair = {
        "fallback_model_name": _FALLBACK,
        "fallback_business_plugin_app_id": _OPEN_AI,
    }

    def block(**keys) -> dict:
        llm = {"model_name": "kizen/pro", "prompt": "Hi", **keys}
        if step_type == "call_llm":
            return llm
        return {"type": "llm_decision", "llm_decision": llm}

    live = {"key": "s", "type": step_type, field: block(**pair)}
    payload = {**_LIVE_PAYLOAD, "steps": [live]}

    def edited(warnings: list | None = None, **keys) -> tuple:
        step = {"type": step_type, **normalize_step_patch(
            {field: block(**keys)}, "s", step_type, payload, "patients", warnings
        )}  # fmt: skip
        return _fallbacks({"steps": [step]})[0]

    kept = (_FALLBACK, _OPEN_AI)
    assert edited() == edited(**pair) == edited(fallback_model_name=_FALLBACK) == kept
    assert edited(fallback_model_name=None) == (None, None)
    with pytest.raises(PlanError, match="the step's own model_name"):
        edited(fallback_model_name="kizen/pro")
    _serve_llm_catalog(monkeypatch)
    warnings: list[str] = []
    assert edited(warnings, model_name=_FALLBACK) == (None, None)
    assert "its new model" in warnings[0]
    with pytest.raises(PlanError, match="the step's own model_name"):
        edited(model_name=_FALLBACK, **pair)


@pytest.mark.parametrize("app", [_EXPANDED_OPEN_AI, None], ids=["app", "no-app"])
def test_unrelated_writes_leave_a_live_fallback_out(live_mcp_automation, app):
    """Kizen keeps what a PUT leaves out, and refuses a sent fallback that
    equals the primary (confirmed live 2026-12-22)."""
    import respx

    from kizen_builder.tools import automations as auto_tools
    from tests.conftest import AUTOMATIONS_URL

    raw = _set_live_fallback(live_mcp_automation, "kizen/pro", app)
    for step in raw["steps"]:
        step["action_call_llm"]["model_name"] = "kizen/pro"
    rows = [{"id": raw["id"], "api_name": raw["api_name"], "active": True}]
    with respx.mock() as router:
        router.get(AUTOMATIONS_URL).respond(json={"results": rows, "next": None})
        router.get(f"{AUTOMATIONS_URL}/{raw['id']}").respond(json=raw)
        put = router.put(f"{AUTOMATIONS_URL}/{raw['id']}").respond(json=raw)
        shown = auto_tools.show_automation(raw["api_name"])["payload"]
        auto_tools.roundtrip_automation(raw["api_name"], execute=True)
        report = auto_tools.patch_steps(
            raw["api_name"], lambda p, r: p["steps"], execute=True
        )["report"]
    kept = [("kizen/pro", _OPEN_AI if app else "-")] * 2
    assert _fallbacks(shown) == _fallbacks({"steps": report}) == kept
    assert put.call_count == 2
    for call in put.calls:
        assert _fallbacks(json.loads(call.request.content)) == [("-", "-")] * 2


def test_semantic_diff_never_shows_an_apps_secrets(live_mcp_automation):
    before = live_mcp_automation
    after = _set_live_fallback(copy.deepcopy(before))
    after["steps"][0]["action_call_llm"]["business_plugin_app"] = _EXPANDED_OPEN_AI
    lines = semantic_diff(before, after)
    assert _OPEN_AI in [line[2] for line in lines]
    assert "sk-****" not in json.dumps(lines)


def test_find_relationship_field_auto_detects_unambiguous_hop(monkeypatch):
    """LiveContext.find_relationship_field is the auto-detect fallback used
    when a related_object_field destination omits relationship_field_ref."""
    ctx = LiveContext()
    fake_object = {
        "fields": [
            {"api_name": "unrelated", "relation_target": None, "id": "aaaa"},
            {"api_name": "patient_rel", "relation_target": "patients", "id": "bbbb"},
        ]
    }
    monkeypatch.setattr(ctx, "object_data", lambda api_name: fake_object)
    assert ctx.find_relationship_field("encounters", "patients") == "bbbb"
    assert ctx.find_relationship_field("encounters", "nonexistent_object") is None


def test_find_relationship_field_ambiguous_returns_none(monkeypatch):
    """Two candidate relationship fields to the same object — refuse to
    guess; the caller must set relationship_field_ref explicitly."""
    ctx = LiveContext()
    fake_object = {
        "fields": [
            {
                "api_name": "primary_patient",
                "relation_target": "patients",
                "id": "aaaa",
            },
            {
                "api_name": "referring_patient",
                "relation_target": "patients",
                "id": "bbbb",
            },
        ]
    }
    monkeypatch.setattr(ctx, "object_data", lambda api_name: fake_object)
    assert ctx.find_relationship_field("encounters", "patients") is None


def test_create_related_entity_reduces_expanded_variable_refs(patch_live_lookups):
    """Regression: a live GET of create_related_entity expands
    new_entity_stage/new_entity_owner_variable/target_variable to full
    objects. The server 400s if those are echoed back unchanged on write --
    it wants a bare stage id and bare variable *names* respectively."""
    spec = {
        "api_name": "cre_test",
        "name": "CRE Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "create",
                "step_type": "create_related_entity",
                "order": 0,
                "parent_key": None,
                "action_create_related_entity": {
                    "target_object": "patients",
                    "target_custom_object": "patients",
                    "new_entity_owner_variable": {
                        "id": "11111111-1111-1111-1111-111111111111",
                        "name": "owner",
                        "data_type": "employee",
                    },
                    "new_entity_stage": {
                        "id": "22222222-2222-2222-2222-222222222222",
                        "name": "New",
                        "deleted": False,
                    },
                    "target_variable": {
                        "id": "33333333-3333-3333-3333-333333333333",
                        "name": "new_record",
                        "data_type": "entity",
                    },
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_create_related_entity"]
    assert action["new_entity_owner_variable"] == "owner"
    assert action["new_entity_stage"] == "22222222-2222-2222-2222-222222222222"
    assert action["target_variable"] == "new_record"


def _related_entity_spec(target_object: str, field: str, **extra) -> dict:
    block = {
        "target_custom_object": "encounters",
        "new_entity_name": "Follow-up",
        "new_entity_owner_type": "assign_from_context_record",
        "context_entity_field": field,
        **extra,
    }
    return {
        **_one_step_spec("create_related_entity", block),
        "target_object": target_object,
    }


@pytest.mark.parametrize(
    "target_object, field, planned, many",
    [
        ("patients", "encounters", "add_only", "is"),
        ("document_sets", "primary_audit_log_record", "overwrite", "isn't"),
    ],
    ids=["to-many", "to-one"],
)
def test_create_related_entity_resolution_follows_cardinality(
    patch_live_lookups, target_object, field, planned, many
):
    """overwrite on a to-many field unlinks every record already related."""
    (op,) = plan_create_automation(
        _related_entity_spec(target_object, field)
    ).operations
    block = op.payload["steps"][0]["action_create_related_entity"]
    assert block["context_entity_field_resolution"] == planned
    assert op.preview["defaults"] == [
        f"step 'only' context_entity_field_resolution: '{planned}' "
        f"(context_entity_field {many} to-many)"
    ]


def test_create_related_entity_explicit_resolution_wins(patch_live_lookups):
    spec = _related_entity_spec(
        "patients", "encounters", context_entity_field_resolution="overwrite"
    )
    (op,) = plan_create_automation(spec).operations
    block = op.payload["steps"][0]["action_create_related_entity"]
    assert block["context_entity_field_resolution"] == "overwrite"
    assert "defaults" not in op.preview


_CRE_STEP_ID = "6a2e4c8f-1b3d-4f5a-9c7e-0d2b4f6a8c05"


@pytest.mark.parametrize(
    "live_resolution, planned",
    [("overwrite", "overwrite"), (None, "add_only")],
)
def test_update_omitting_the_context_resolution_keeps_the_live_one(
    patch_live_lookups, monkeypatch, live_resolution, planned
):
    import kizen_builder.tools.planners.automations as ma

    spec = _related_entity_spec("patients", "encounters")
    spec["steps"][0]["id"] = _CRE_STEP_ID
    live_step = {
        "id": _CRE_STEP_ID,
        "step_type": "create_related_entity",
        "order": 0,
        "description": "Create",
        "user_description": "",
        "parent_step_id": None,
        "parent_condition": "",
        "action_on_failure": "silent_continue",
        "should_skip_execution": False,
        "error_notification_severity_level": "inherit",
        "action_create_related_entity": {
            "context_entity_field_resolution": live_resolution
        },
    }
    spec["steps"][0].update(_live_step_keys(live_step))
    raw = {
        "id": "7b3f5d9a-2c4e-4a6b-8d0f-1e3a5c7b9d06",
        "api_name": spec["api_name"],
        "name": spec["name"],
        "revision": 2,
        "active": False,
        "triggers": [],
        "steps": [live_step],
    }
    listing = [{"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    (op,) = plan_update_automation(spec).operations
    block = op.payload["steps"][0]["action_create_related_entity"]
    assert block["context_entity_field_resolution"] == planned
    if live_resolution:
        assert "only" in op.preview["keeps_live"]
        assert "defaults" not in op.preview
    else:
        assert "only" not in op.preview.get("keeps_live", [])
        assert len(op.preview["defaults"]) == 1


@pytest.mark.parametrize(
    "target", ["client_client", {"name": "client_client"}, {"id": "client_client"}]
)
def test_create_related_entity_on_contacts_refused(patch_live_lookups, target):
    spec = _one_step_spec(
        "create_related_entity",
        {
            "target_custom_object": target,
            "new_entity_name": "x",
            "new_entity_name_html": "<p>x</p>",
            "new_entity_owner_type": "assign_from_context_record",
        },
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == (
        "step 'only': Kizen can't create a Contact from create_related_entity "
        '("contact creation not supported"). Create it in a code_step with POST '
        '/records/client_client/add — see "Find or create a Contact by email" in '
        "kizen docs show automation-patterns."
    )


# ---------------------------------------------------------------------------
# create_related_entity: new_entity_fields and the owner/stage resolutions
# ---------------------------------------------------------------------------

_ENCOUNTERS_ID = "98649f6d-b809-4c9a-980d-8ee54708a8a6"
_CHIEF_COMPLAINT = "917f55b0-ee54-49d6-a386-a9975f27fffd"
_PRIORITY = "b60325b2-2b94-4128-aabe-e1b01c0da0df"


def _new_fields_spec(*items, **extra) -> dict:
    spec = _one_step_spec(
        "create_related_entity",
        {
            "target_custom_object": "encounters",
            "new_entity_name": "Follow-up",
            "new_entity_owner_type": "assign_from_context_record",
            "new_entity_fields": list(items),
            **extra,
        },
    )
    spec["steps"].insert(
        0,
        {
            "key": "declare",
            "step_type": "initialize_variable",
            "order": 0,
            "parent_key": None,
            "action_initialize_variable": {
                "variable": {
                    "name": "visit",
                    "data_type": "entity",
                    "data_subtype": "encounters",
                }
            },
        },
    )
    spec["steps"][1].update(order=1, parent_key="declare")
    return spec


def _built_new_fields(*items, **extra) -> dict:
    payload = _build(_new_fields_spec(*items, **extra))
    return payload["steps"][1]["action_create_related_entity"]


def _field_id(obj: str, field: str) -> str:
    fields = load_fixture(f"objects/{obj}.json")["fields"]
    return next(f["id"] for f in fields if f["api_name"] == field)


@pytest.mark.parametrize(
    "source, sent",
    [
        (
            {"type": "specific_value", "value": "Chest pain"},
            {"type": "specific_value", "value": "Chest pain"},
        ),
        (
            {"type": "context_entity_field", "field": "patients.mrn"},
            {"type": "context_entity_field", "field": _field_id("patients", "mrn")},
        ),
        (
            {
                "type": "related_object_field",
                "relationship_field": "patients.encounters",
                "field": "encounters.department",
            },
            {
                "type": "related_object_field",
                "relationship_field": _field_id("patients", "encounters"),
                "field": _field_id("encounters", "department"),
            },
        ),
        (
            {"type": "automation_variable", "variable": {"name": "visit"}},
            {"type": "automation_variable", "variable": "visit"},
        ),
        (
            {
                "type": "automation_entity_variable_field",
                "variable": "visit",
                "field": "encounters.department",
            },
            {
                "type": "automation_entity_variable_field",
                "variable": "visit",
                "field": _field_id("encounters", "department"),
            },
        ),
    ],
    ids=lambda v: v["type"] if isinstance(v, dict) and "value" not in v else None,
)
def test_new_entity_fields_value_sources(patch_live_lookups, source, sent):
    block = _built_new_fields(
        {"field_to_modify": "chief_complaint", "value_source": source}
    )
    assert block["new_entity_fields"] == [
        {
            "field_to_modify": _CHIEF_COMPLAINT,
            "field_resolution": "overwrite",
            "field_value_mappings": [],
            "value_source": sent,
        }
    ]


def test_new_entity_fields_take_a_field_as_dotted_ref_or_uuid(patch_live_lookups):
    block = _built_new_fields(
        {
            "field_to_modify": "encounters.chief_complaint",
            "field_resolution": "update_if_blank",
            "value_source": {"type": "specific_value", "value": "a"},
        },
        {
            "field_to_modify": _CHIEF_COMPLAINT,
            "value_source": {"type": "specific_value", "value": "b"},
        },
    )
    assert [
        (f["field_to_modify"], f["field_resolution"])
        for f in block["new_entity_fields"]
    ] == [(_CHIEF_COMPLAINT, "update_if_blank"), (_CHIEF_COMPLAINT, "overwrite")]


def test_new_entity_fields_option_label_becomes_its_uuid(patch_live_lookups):
    """Kizen saves a label, then 500s reading the automation (confirmed live
    2026-12-08)."""
    emergency = _option_id("encounters", "encounter_priority", "Emergency")
    for field in ("encounter_priority", _PRIORITY):
        block = _built_new_fields(
            {
                "field_to_modify": field,
                "value_source": {"type": "specific_value", "value": "Emergency"},
            }
        )
        (item,) = block["new_entity_fields"]
        assert item["value_source"] == {"type": "specific_value", "value": emergency}
    with pytest.raises(PlanError, match="'Someday' isn't an option of"):
        _built_new_fields(
            {
                "field_to_modify": "encounter_priority",
                "value_source": {"type": "specific_value", "value": "Someday"},
            }
        )


@pytest.mark.parametrize("value, sent", [(42, "42"), (12.5, "12.5"), ("", "")])
def test_new_entity_fields_numbers_go_as_strings(patch_live_lookups, value, sent):
    block = _built_new_fields(
        {
            "field_to_modify": "duration_minutes",
            "value_source": {"type": "specific_value", "value": value},
        }
    )
    assert block["new_entity_fields"][0]["value_source"]["value"] == sent


def test_new_entity_fields_left_out_is_sent_empty(patch_live_lookups):
    """A PUT of `[]` clears the live list, as `fields_to_modify` does."""
    block = _build(_related_entity_spec("patients", "encounters"))["steps"][0][
        "action_create_related_entity"
    ]
    assert block["new_entity_fields"] == []
    assert "new_entity_owner_resolution" not in block
    assert "new_entity_stage_resolution" not in block


def test_new_entity_resolutions_are_sent_when_set(patch_live_lookups):
    block = _built_new_fields(
        new_entity_owner_resolution="update_if_blank",
        new_entity_stage_resolution="overwrite",
    )
    assert block["new_entity_owner_resolution"] == "update_if_blank"
    assert block["new_entity_stage_resolution"] == "overwrite"


@pytest.mark.parametrize("field", ["name", "owner", "encounters.owner"])
def test_new_entity_fields_refuse_name_owner_and_stage(patch_live_lookups, field):
    name = field.rsplit(".", 1)[-1]
    with pytest.raises(PlanError) as e:
        _built_new_fields(
            {
                "field_to_modify": field,
                "value_source": {"type": "specific_value", "value": "x"},
            }
        )
    assert str(e.value) == (
        f"step 'only': new_entity_fields can't set {name}; use new_entity_name, "
        "new_entity_owner_type or new_entity_stage"
    )


def test_new_entity_fields_refuse_stage_on_a_pipeline(patch_live_lookups):
    deals = load_fixture("objects/deals.json")
    stage = next(f["id"] for f in deals["fields"] if f["api_name"] == "stage")
    spec = _new_fields_spec(
        {"field_to_modify": stage, "value_source": {"type": "specific_value"}}
    )
    spec["steps"][1]["action_create_related_entity"]["target_custom_object"] = "deals"
    with pytest.raises(PlanError, match="new_entity_fields can't set stage"):
        _build(spec)


def test_new_entity_fields_refuse_a_stray_item_key(patch_live_lookups):
    """`specific_field_value` is a read mirror; a value goes in value_source."""
    with pytest.raises(PlanError) as e:
        _built_new_fields(
            {
                "field_to_modify": "chief_complaint",
                "value_source": {"type": "specific_value", "value": "x"},
                "value_type": "specific_value",
            }
        )
    assert str(e.value) == (
        "step 'only': new_entity_fields[0]: value_type isn't an item key. Item "
        "keys: field_resolution, field_to_modify, field_value_mappings, "
        "value_source"
    )


def test_new_entity_fields_never_send_read_only_item_keys(patch_live_lookups):
    block = _built_new_fields(
        {
            "id": "aa14b254-4e2d-49e6-ae48-fc9fdf795e79",
            "field_to_modify": {"id": _CHIEF_COMPLAINT, "field_type": "text"},
            "value_source": {
                "type": "specific_value",
                "value": "x",
                "field": None,
                "variable": None,
                "relationship_field": None,
                "value_custom_object": None,
            },
            "specific_field_value": {"value": "x"},
        }
    )
    assert block["new_entity_fields"] == [
        {
            "field_to_modify": _CHIEF_COMPLAINT,
            "field_resolution": "overwrite",
            "field_value_mappings": [],
            "value_source": {"type": "specific_value", "value": "x"},
        }
    ]


def test_steps_edit_takes_new_entity_fields(patch_live_lookups):
    from kizen_builder.tools.automations import normalize_step_patch

    block = _new_fields_spec(
        {
            "field_to_modify": "encounter_priority",
            "value_source": {"type": "specific_value", "value": "Urgent"},
        },
        new_entity_owner_resolution="update_if_blank",
    )["steps"][1]["action_create_related_entity"]
    patch = normalize_step_patch(
        {"action_create_related_entity": block},
        "edited",
        "create_related_entity",
        _LIVE_PAYLOAD,
        "patients",
    )
    built = patch["action_create_related_entity"]
    assert built["new_entity_owner_resolution"] == "update_if_blank"
    assert built["new_entity_fields"][0]["value_source"]["value"] == _option_id(
        "encounters", "encounter_priority", "Urgent"
    )


def test_modify_related_bare_field_resolves_on_object_to_modify(patch_live_lookups):
    """It used to resolve on the automation's own object."""
    spec = _one_step_spec(
        "modify_related_entities",
        {
            "object_to_modify": "encounters",
            "relationship_field_ref": "patients.encounters",
            "fields_to_modify": [
                {
                    "field_to_modify": "name",
                    "value_type": "specific_value",
                    "specific_field_value": "x",
                }
            ],
        },
    )
    action = _build(spec)["steps"][0]["action_modify_related_entities"]
    assert action["fields_to_modify"][0]["field_to_modify"] == _field_id(
        "encounters", "name"
    )


# The UI-built capture: two items and an update_if_blank owner resolution.
_NEF_FIXTURE = "automations/create_related_new_entity_fields.raw.json"


def test_new_entity_fields_read_rebuilds_to_the_write_shape():
    """Item ids, the `specific_field_value` mirror, `value_datatype` and the
    null value-source keys stay behind, with no lookup."""
    from kizen_builder.models.spec.automations_actions_data import (
        ActionCreateRelatedEntityConfig,
    )
    from kizen_builder.translate import live_to_payload

    raw = load_fixture(_NEF_FIXTURE)
    (block,) = [
        s["action_create_related_entity"]
        for s in live_to_payload(raw)["steps"]
        if s["type"] == "create_related_entity"
    ]
    ActionCreateRelatedEntityConfig.model_validate(block)
    assert block["new_entity_owner_resolution"] == "update_if_blank"
    assert block["new_entity_stage_resolution"] == "overwrite"
    assert block["new_entity_fields"] == [
        {
            "field_to_modify": "e7f1ddd1-7861-4328-94b3-1f9008c81f24",
            "field_resolution": "overwrite",
            "field_value_mappings": [],
            "value_source": {
                "type": "specific_value",
                "value": "probe text",
            },
        },
        {
            "field_to_modify": "26a5e221-1ecb-46c7-bca4-7b7e53481cd0",
            "field_resolution": "update_if_blank",
            "field_value_mappings": [],
            "value_source": {
                "type": "specific_value",
                "value": "42",
            },
        },
    ]


@pytest.fixture
def nef_live(patch_live_lookups, monkeypatch):
    """The UI-built capture as the live automation, its object served by the
    patients fixture and the created record's by encounters."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture(_NEF_FIXTURE)
    patients = load_fixture("objects/patients.json")
    raw["custom_object"].update(id=patients["id"], name="patients")
    (step,) = [s for s in raw["steps"] if s["step_type"] == "create_related_entity"]
    block = step["action_create_related_entity"]
    block["target_custom_object"].update(id=_ENCOUNTERS_ID, name="encounters")
    for item, field in zip(
        block["new_entity_fields"], ("clinical_notes", "duration_minutes"), strict=True
    ):
        item["field_to_modify"]["id"] = _field_id("encounters", field)
    listing = [*ma.list_automations(), {"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _nef_spec(raw: dict) -> dict:
    spec = _capture_spec(raw)
    spec["target_object"] = "patients"
    for step in spec["steps"]:
        if step["step_type"] == "initialize_variable":
            step["action_initialize_variable"]["variable"].pop("is_return_variable")
    return spec


def _nef_block(spec: dict) -> dict:
    (step,) = [s for s in spec["steps"] if s["step_type"] == "create_related_entity"]
    return step["action_create_related_entity"]


def test_diff_of_the_unchanged_new_entity_fields_capture_is_empty(nef_live):
    """The spec has no `value_datatype`, as a hand-written one wouldn't; the
    live read has it."""
    assert diff_automation(_nef_spec(nef_live))["diff"] == []


def test_a_spec_items_value_datatype_is_never_sent(nef_live):
    """Kizen sets it from the target field's type."""
    spec = _nef_spec(nef_live)
    for item in _nef_block(spec)["new_entity_fields"]:
        item["value_source"]["value_datatype"] = "string"
    assert diff_automation(spec)["diff"] == []


def test_diff_shows_a_dropped_new_entity_field_without_item_ids(nef_live):
    spec = _nef_spec(nef_live)
    _nef_block(spec)["new_entity_fields"].pop()
    (change,) = diff_automation(spec)["diff"]
    assert change["path"].endswith("action_create_related_entity.new_entity_fields[1]")
    assert change["before"]["field_to_modify"] == _field_id(
        "encounters", "duration_minutes"
    )
    assert "id" not in change["before"]
    assert change["after"] == "<absent>"


_CRE_KEPT = {
    "variable_field_resolution": ("update_if_blank", "overwrite"),
    "existing_record_found_action": ("create_append_suffix", "error_do_not_create"),
    "archived_record_found_action": ("unarchive", "overwrite"),
    "new_entity_owner_resolution": ("update_if_blank", "overwrite"),
    "new_entity_stage_resolution": ("update_if_blank", "overwrite"),
}


@pytest.mark.parametrize("key", sorted(_CRE_KEPT))
def test_update_omitting_a_create_record_setting_keeps_live(nef_live, key):
    """Each one used to reset to its default, which turned a live unarchive
    into delete-and-create."""
    live_value, default = _CRE_KEPT[key]
    (live,) = [
        s for s in nef_live["steps"] if s["step_type"] == "create_related_entity"
    ]
    live["action_create_related_entity"][key] = live_value
    spec = _nef_spec(nef_live)
    _nef_block(spec).pop(key)
    payload, keeps_live = _planned(spec)
    assert _nef_block_of(payload)[key] == live_value
    assert "s01_create_related_entity" in keeps_live

    _nef_block(spec)[key] = default
    payload, keeps_live = _planned(spec)
    assert _nef_block_of(payload)[key] == default


def test_update_omitting_a_default_create_record_setting_names_no_step(nef_live):
    spec = _nef_spec(nef_live)
    _nef_block(spec).pop("new_entity_stage_resolution")
    payload, keeps_live = _planned(spec)
    assert _nef_block_of(payload)["new_entity_stage_resolution"] == "overwrite"
    assert "s01_create_related_entity" not in keeps_live


def _nef_block_of(payload: dict) -> dict:
    (step,) = [s for s in payload["steps"] if s["type"] == "create_related_entity"]
    return step["action_create_related_entity"]


def test_notify_member_via_email_normalizes_team_member_and_message_id(
    patch_live_lookups,
):
    spec = {
        "api_name": "notify_test",
        "name": "Notify Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_email",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_email": {
                    "team_member": {"type": "owner"},
                    "email_template_id": "11111111-1111-1111-1111-111111111111",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_email"]
    assert action["team_member"] == {"type": "owner"}
    assert action["id"] == "11111111-1111-1111-1111-111111111111"


def test_notify_member_via_text_normalizes_team_member(patch_live_lookups):
    spec = {
        "api_name": "notify_text_test",
        "name": "Notify Text Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {
                        "type": "last_active_role",
                        "role_id": "22222222-2222-2222-2222-222222222222",
                    },
                    "content": "Reminder: class starts soon.",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    assert action["team_member"] == {
        "type": "last_active_role",
        "role_id": "22222222-2222-2222-2222-222222222222",
    }
    assert action["content"] == "Reminder: class starts soon."
    assert action["html_content"] == "<p>Reminder: class starts soon.</p>"
    assert "base_message_id" not in action


def test_notify_member_via_text_rerenders_stale_html_content(patch_live_lookups):
    spec = {
        "api_name": "notify_text_html_test",
        "name": "Notify Text HTML Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "plain",
                    "html_content": "<p>custom <b>markup</b></p>",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    assert action["html_content"] == "<p>plain</p>"


def test_notify_member_via_text_renders_merge_field_span(patch_live_lookups):
    spec = {
        "api_name": "notify_text_merge_test",
        "name": "Notify Text Merge Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "Hi {{ entity_record.owner }}, please review.",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    assert action["content"] == "Hi {{ entity_record.owner }}, please review."
    assert action["html_content"] == (
        '<p>Hi <span class="kzn-merge-field" '
        'data-merge-field-fallback-label="Owner" '
        'data-merge-field-relationship="entity_record.owner">'
        "{{ entity_record.owner }}</span>, please review.</p>"
    )


def test_notify_member_via_text_merge_field_pseudo_field_falls_back_to_title_case(
    patch_live_lookups,
):
    """entity_record pseudo-fields (link_url, created, estimated_close_date,
    ...) aren't real object fields — no field-metadata lookup succeeds, so
    the label falls back to a title-cased reading of the api_name."""
    spec = {
        "api_name": "notify_text_merge_unknown_test",
        "name": "Notify Text Merge Unknown Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "{{ entity_record.link_url }}",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    assert 'data-merge-field-fallback-label="Link Url"' in action["html_content"]


def test_notify_member_via_text_merge_field_reserved_namespaces(patch_live_lookups):
    """team_member.* (the notified team member's own fields) and business.*
    (tenant settings) are reserved merge-field namespaces, not custom object
    api_names, and neither carries `objectname` — confirmed from a live
    capture (2026-08-26). The specific label VALUES asserted below
    ("Team Member First Name", "Business Zip/Postal Code") are also from
    that same live capture, for these two exact tokens — not a claim that
    labels in these namespaces are generally derivable from the field
    api_name; an unrecognized token in either namespace still falls back to
    a title-cased guess (merge_fields._fallback_label)."""
    spec = {
        "api_name": "notify_text_merge_namespaces_test",
        "name": "Notify Text Merge Namespaces Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "{{ team_member.first_name }} {{ business.postal_code }}",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    assert (
        'data-merge-field-relationship="team_member.first_name"'
        in action["html_content"]
    )
    assert (
        'data-merge-field-fallback-label="Team Member First Name"'
        in action["html_content"]
    )
    assert (
        'data-merge-field-relationship="business.postal_code"' in action["html_content"]
    )
    assert (
        'data-merge-field-fallback-label="Business Zip/Postal Code"'
        in action["html_content"]
    )
    assert "data-merge-field-objectname" not in action["html_content"]


def test_notify_member_via_text_merge_field_custom_object_namespace_gains_objectname(
    patch_live_lookups,
):
    """A namespace that is a real custom-object api_name — not one of
    merge_fields.RESERVED_NAMESPACES — gets `data-merge-field-objectname`
    holding the object's DISPLAY name, confirmed from a live capture
    (2026-08-26): `object_with_workflow` -> "object with workflow", `county`
    -> "County". No committed fixture uses a real custom-object api_name as
    a merge-field namespace (every fixture uses `custom_objects`, the
    pseudo-token for the automation's own target_object — see
    test_call_llm_derives_html_prompt_from_plain_prompt), so this uses the
    `patients` object fixture directly as the namespace instead — a real,
    already-committed object record, just not one previously exercised in
    this position. This is the gap the repo's own fixtures don't cover
    (BCLI-027)."""
    patients = load_fixture("objects/patients.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    spec = {
        "api_name": "notify_text_merge_objectname_test",
        "name": "Notify Text Merge Objectname Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "{{ patients.mrn }}",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    assert action["html_content"] == (
        '<p><span class="kzn-merge-field" '
        f'data-merge-field-fallback-label="{mrn["display_name"]}" '
        'data-merge-field-relationship="patients.mrn" '
        f'data-merge-field-objectname="{patients["display_name"]}">'
        "{{ patients.mrn }}</span></p>"
    )


def test_notify_member_via_text_merge_field_automation_variable_is_literal(
    patch_live_lookups,
):
    """automation_variable.<name> tokens are NOT title-cased by Kizen at all
    — the fallback-label is the literal variable name as authored. Confirmed
    from committed fixtures, not a live capture done for this item:
    tests/fixtures/automations/llm_comparison.raw.json:296
    (`fallback-label="llm_extract_output"`) and
    on_or_around_date_goto.raw.json:1230
    (`fallback-label="classification_total"`). Reserved namespace, so no
    `objectname` either."""
    spec = {
        "api_name": "notify_text_merge_automation_variable_test",
        "name": "Notify Text Merge Automation Variable Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "{{ automation_variable.llm_extract_output }}",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    assert (
        'data-merge-field-fallback-label="llm_extract_output"' in action["html_content"]
    )
    assert "data-merge-field-objectname" not in action["html_content"]


def test_notify_member_via_text_merge_field_automation_history(patch_live_lookups):
    """automation_history.<field> is a reserved namespace (no objectname).
    Its label is NOT a fixed function of the field: the same token
    (`automation_history.execution_id`) carries "Automation Execution ID" in
    three committed fixtures but "Agentic Workflow Execution ID" in
    `kitchen_sink_triggers.raw.json` and in a live capture — see
    merge-field-markup-captured-live.md's "label is NOT a function of the
    token" finding. This is authoring-time context, not a canonical value,
    so this test does not pin a specific label string for any
    automation_history field — only that a span is produced (relationship
    and namespace classification are correct, no objectname) for both a
    field with a captured-but-contested label and one with none at all."""
    spec = {
        "api_name": "notify_text_merge_automation_history_test",
        "name": "Notify Text Merge Automation History Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": (
                        "{{ automation_history.execution_id }} "
                        "{{ automation_history.automation_id }} "
                        "{{ automation_history.unrecognized_field }}"
                    ),
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    html_content = action["html_content"]
    for field in ("execution_id", "automation_id", "unrecognized_field"):
        assert (
            f'data-merge-field-relationship="automation_history.{field}"'
            in html_content
        )
        assert f"{{{{ automation_history.{field} }}}}" in html_content
    assert "data-merge-field-objectname" not in html_content


def test_notify_member_via_text_merge_field_multi_segment_token(patch_live_lookups):
    """The token regex must match a namespace followed by ONE OR MORE
    dot-separated segments, not exactly two. A real multi-segment
    relationship-hop token — `custom_objects.primary_document_record.id` —
    is committed at
    tests/fixtures/automations/activity_logged_schedule_activity.raw.json:246.
    The pre-existing single-dot regex could not match this at all: the
    token fell through untouched to html.escape and rendered as literal
    `{{ ... }}` braces in the recipient's message. This test only proves
    the token is captured into a span instead of being silently skipped —
    it does not assert the exact live label ("Primary Document Record
    (ID)"), which requires resolving a relationship hop this item's
    resolvers don't attempt (see _merge_field_resolvers)."""
    spec = {
        "api_name": "notify_text_merge_multi_segment_test",
        "name": "Notify Text Merge Multi Segment Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "parent_key": None,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "{{ custom_objects.primary_document_record.id }}",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_notify_member_via_text"]
    # If the regex still silently skipped the token, this would instead be
    # `<p>{{ custom_objects.primary_document_record.id }}</p>` — plain
    # html-escaped text, no span at all.
    assert action["html_content"] == (
        '<p><span class="kzn-merge-field" '
        'data-merge-field-fallback-label="Primary Document Record Id" '
        'data-merge-field-relationship="custom_objects.primary_document_record.id">'
        "{{ custom_objects.primary_document_record.id }}</span></p>"
    )


def test_manual_trigger_auto_prepended(patch_live_lookups):
    payload = _build(BRANCHING_SPEC)
    types = [t["type"] for t in payload["triggers"]]
    assert types[0] == "manual"
    assert "new_entity_created" in types
    orders = [t["order"] for t in payload["triggers"]]
    assert orders == sorted(orders)


def test_target_object_resolved_to_custom_object_id(patch_live_lookups):
    payload = _build(BRANCHING_SPEC)
    patients = load_fixture("objects/patients.json")
    assert payload["custom_object_id"] == patients["id"]


def test_field_ref_resolved_to_uuid(patch_live_lookups):
    patients = load_fixture("objects/patients.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    spec = {
        "api_name": "cfv_test",
        "name": "CFV Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "set_mrn",
                "step_type": "change_field_value",
                "order": 0,
                "parent_key": None,
                "action_change_field_value": {
                    "field_ref": "patients.mrn",
                    "specific_field_value": "A-1",
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_change_field_value"]["actions"][0]
    assert action["field_to_modify"] == mrn["id"]
    assert action["specific_field_value"] == "A-1"


def test_read_shape_specific_field_value_unwrapped(patch_live_lookups):
    """Live GET wraps values as {value: ...}; writes need the bare scalar."""
    spec = {
        "api_name": "cfv_test",
        "name": "CFV Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "set_mrn",
                "step_type": "change_field_value",
                "order": 0,
                "parent_key": None,
                "action_change_field_value": {
                    "field_ref": "mrn",  # unqualified -> target_object
                    "specific_field_value": {"value": "A-2"},
                },
            }
        ],
    }
    payload = _build(spec)
    action = payload["steps"][0]["action_change_field_value"]["actions"][0]
    assert action["specific_field_value"] == "A-2"


def _cfv_spec(field_to_modify):
    return {
        "api_name": "cfv_test",
        "name": "CFV Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "set",
                "step_type": "change_field_value",
                "order": 0,
                "parent_key": None,
                "action_change_field_value": {
                    "field_to_modify": field_to_modify,
                    "specific_field_value": "x",
                },
            }
        ],
    }


def test_bare_uuid_field_reference_passes_through(patch_live_lookups):
    mrn = "db489b3e-a880-41f7-90b9-312b8cfdd02b"
    payload = _build(_cfv_spec(mrn))
    action = payload["steps"][0]["action_change_field_value"]["actions"][0]
    assert action["field_to_modify"] == mrn
    assert action["specific_field_value"] == "x"


def test_label_on_unknown_uuid_field_refused(patch_live_lookups):
    uuid_val = "12345678-1234-4321-8765-123456789abc"
    with pytest.raises(PlanError) as e:
        _build(_cfv_spec(uuid_val))
    assert str(e.value) == (
        f"step 'set': field '{uuid_val}' isn't a field of 'patients'."
    )


# ---------------------------------------------------------------------------
# change_field_value: option labels resolve to option UUIDs
# ---------------------------------------------------------------------------


def _option_id(obj: str, field: str, name: str) -> str:
    fields = load_fixture(f"objects/{obj}.json")["fields"]
    (fld,) = [f for f in fields if f["api_name"] == field]
    return next(o["id"] for o in fld["options"] if o["name"] == name)


def _set_field_spec(target: str, field_ref, value) -> dict:
    return {
        "api_name": "cfv_label_test",
        "name": "CFV Label Test",
        "type": "record_based",
        "target_object": target,
        "steps": [
            {
                "key": "set",
                "step_type": "change_field_value",
                "order": 0,
                "parent_key": None,
                "action_change_field_value": {
                    "field_ref": field_ref,
                    "specific_field_value": value,
                },
            }
        ],
    }


def _set_value(target: str, field_ref, value):
    payload = _build(_set_field_spec(target, field_ref, value))
    action = payload["steps"][0]["action_change_field_value"]["actions"][0]
    return action["specific_field_value"]


@pytest.mark.parametrize(
    "target, field_ref, value, expected",
    [
        ("deals", "stage", "Closed Won", ("deals", "stage", "Closed Won")),
        ("deals", "deals.stage", "negotiation", ("deals", "stage", "Negotiation")),
        ("deals", "stage", "closed_won", ("deals", "stage", "Closed Won")),
        (
            "encounters",
            "encounter_priority",
            "urgent",
            ("encounters", "encounter_priority", "Urgent"),
        ),
        (
            "patients",
            "preferred_contact_method",
            "Email",
            ("patients", "preferred_contact_method", "Email"),
        ),
    ],
)
def test_change_field_value_option_label_resolves(
    patch_live_lookups, target, field_ref, value, expected
):
    assert _set_value(target, field_ref, value) == _option_id(*expected)


def test_change_field_value_checkboxes_labels_resolve(patch_live_lookups):
    wheelchair = _option_id("encounters", "special_arrangements", "Wheelchair")
    interpreter = _option_id("encounters", "special_arrangements", "Interpreter")
    value = _set_value(
        "encounters", "special_arrangements", ["wheelchair", interpreter]
    )
    assert value == [wheelchair, interpreter]
    assert _set_value("encounters", "special_arrangements", ["Interpreter"]) == [
        interpreter
    ]


def test_change_field_value_unknown_stage_refused(patch_live_lookups):
    with pytest.raises(PlanError) as e:
        _build(_set_field_spec("deals", "stage", "Closed Lost"))
    assert str(e.value) == (
        "step 'set': stage 'Closed Lost' isn't a stage of 'Deals'. "
        "Stages: Prospecting, Negotiation, Closed Won"
    )


def test_change_field_value_unknown_option_refused(patch_live_lookups):
    with pytest.raises(PlanError) as e:
        _build(_set_field_spec("encounters", "special_arrangements", ["Cane"]))
    assert str(e.value) == (
        "step 'set': 'Cane' isn't an option of 'special_arrangements' on "
        "'encounters'. Options: Wheelchair, Walker / Crutches, Interpreter, "
        "Oxygen, Other"
    )


def test_change_field_value_text_value_unchanged(patch_live_lookups):
    assert _set_value("patients", "mrn", "Closed Won") == "Closed Won"
    assert _set_value("deals", "deal_value", "100") == "100"


def _no_lookup_action(field, value):
    from kizen_builder.tools.planners.automations import _change_field_value_action
    from kizen_builder.translate import _SHIM_CTX

    auto = AutomationDef.model_validate(_set_field_spec("deals", "stage", None))
    a = {"field_to_modify": field, "specific_field_value": value}
    return _change_field_value_action(a, auto, _SHIM_CTX, "deals")[
        "specific_field_value"
    ]


def test_change_field_value_uuids_and_read_shapes_need_no_lookup():
    stage_field = load_fixture("objects/deals.json")["fields"][0]
    won = "aaaaaaaa-0000-4000-8000-000000000003"
    read_field = {**stage_field, "name": "stage"}
    assert _no_lookup_action(stage_field["id"], won) == won
    assert _no_lookup_action(read_field, {"id": won, "name": "Closed Won"}) == won
    picks = [
        {"id": "5713f483-ce2a-4c7a-bd19-a35f13e5e8a5", "name": "W", "deleted": False},
        {"id": "271cd77c-0a13-4486-b075-47d808d0528c", "name": "I", "deleted": False},
    ]
    assert _no_lookup_action(read_field, picks) == [p["id"] for p in picks]


def test_change_field_value_label_on_uuid_field(patch_live_lookups):
    """`steps get` prints the field as a UUID; editing its value to a label
    looks the field up by id instead of saving an unreadable automation."""
    stage = load_fixture("objects/deals.json")["fields"][0]["id"]
    assert _set_value("deals", stage, "closed won") == _option_id(
        "deals", "stage", "Closed Won"
    )
    with pytest.raises(PlanError, match="stage 'Closed Lost' isn't a stage of"):
        _set_value("deals", stage, "Closed Lost")
    spec = _set_field_spec(None, stage, "Closed Won")
    del spec["target_object"]
    spec["type"] = "global"
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == (
        "step 'set': 'Closed Won' looks like an option label, but the field is "
        "given as a UUID, so its options can't be looked up. Name the field as "
        '"<object>.<field>", or give the option\'s UUID.'
    )


def test_change_field_value_blank_value_is_not_a_label(patch_live_lookups):
    stage = load_fixture("objects/deals.json")["fields"][0]["id"]
    assert _set_value("deals", "stage", "") == ""
    spec = _set_field_spec(None, stage, "")
    del spec["target_object"]
    spec["type"] = "global"
    action = _build(spec)["steps"][0]["action_change_field_value"]["actions"][0]
    assert action["specific_field_value"] == ""


def test_modify_related_entities_fields_to_modify_resolve_labels(patch_live_lookups):
    spec = {
        "api_name": "mre_label_test",
        "name": "MRE Label Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "modify",
                "step_type": "modify_related_entities",
                "order": 0,
                "parent_key": None,
                "action_modify_related_entities": {
                    "object_to_modify": "encounters",
                    "relationship_field_ref": "patients.encounters",
                    "fields_to_modify": [
                        {
                            "field_ref": "encounters.encounter_priority",
                            "value_type": "specific_value",
                            "specific_field_value": "Emergency",
                        }
                    ],
                },
            }
        ],
    }
    action = _build(spec)["steps"][0]["action_modify_related_entities"]
    (change,) = action["fields_to_modify"]
    assert change["specific_field_value"] == _option_id(
        "encounters", "encounter_priority", "Emergency"
    )
    spec["steps"][0]["action_modify_related_entities"]["fields_to_modify"][0][
        "specific_field_value"
    ] = "Someday"
    with pytest.raises(PlanError, match="'Someday' isn't an option of"):
        _build(spec)
    # As `steps get` prints it: both the object and the field by UUID.
    block = spec["steps"][0]["action_modify_related_entities"]
    block["object_to_modify"] = load_fixture("objects/encounters.json")["id"]
    block["fields_to_modify"][0].update(
        field_ref="b60325b2-2b94-4128-aabe-e1b01c0da0df",
        specific_field_value="emergency",
    )
    action = _build(spec)["steps"][0]["action_modify_related_entities"]
    assert action["fields_to_modify"][0]["specific_field_value"] == _option_id(
        "encounters", "encounter_priority", "Emergency"
    )


def test_steps_add_change_field_value_resolves_stage_name(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step

    step = {
        "key": "escalate",
        "step_type": "change_field_value",
        "action_change_field_value": {
            "field_ref": "stage",
            "specific_field_value": "Negotiation",
        },
    }
    wire = build_wire_step(step, _LIVE_PAYLOAD, "deals")
    (action,) = wire["action_change_field_value"]["actions"]
    assert action["specific_field_value"] == "aaaaaaaa-0000-4000-8000-000000000002"


def test_diff_change_field_value_label_matches_its_live_read(
    patch_live_lookups, monkeypatch
):
    """A label spec diffs clean against the read of what it created: the
    read expands the option, and the label resolves to the same UUID."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/activity_logged_schedule_activity.raw.json")
    (step,) = [s for s in raw["steps"] if s["id"].startswith("bf8742aa")]
    block = step["action_change_field_value"]
    block["actions"] = block["actions"][:1]
    step.update(parent_step_id=None, order=0)
    raw["steps"] = [step]
    raw["triggers"] = [t for t in raw["triggers"] if t["trigger_type"] == "manual"]
    monkeypatch.setattr(
        ma, "get_automation", lambda api: {"id": raw["id"], "raw": raw, **raw}
    )
    monkeypatch.setattr(
        ma, "list_automations", lambda: [{"api_name": raw["api_name"], "id": raw["id"]}]
    )
    spec = {
        "api_name": raw["api_name"],
        "name": raw["name"],
        "type": "record_based",
        "target_object": "document_sets",
        "triggers": [
            {
                "trigger_type": "manual",
                "order": 0,
                "id": raw["triggers"][0]["id"],
                "description": raw["triggers"][0]["description"],
            }
        ],
        "steps": [
            {
                "key": "classify",
                "id": step["id"],
                "step_type": "change_field_value",
                "order": 0,
                "parent_key": None,
                "description": step["description"],
                "action_on_failure": step["action_on_failure"],
                "action_change_field_value": {
                    "field_ref": "document_classification_status",
                    "specific_field_value": "classified",
                },
            }
        ],
    }
    cfv_lines = [
        d
        for d in diff_automation(spec)["diff"]
        if "action_change_field_value" in d["path"]
    ]
    assert cfv_lines == []


def test_update_pipeline_status_points_at_the_stage_field(patch_live_lookups):
    spec = _set_field_spec("deals", "stage", "Negotiation")
    expected = (
        "step 'set': Kizen's automation builder has no move-stage step. Move "
        "the record with a change_field_value step on the stage field: "
        '{"step_type": "change_field_value", "action_change_field_value": '
        '{"field_ref": "stage", "specific_field_value": "<stage name>"}}'
    )
    step = spec["steps"][0]
    del step["action_change_field_value"]
    step["step_type"] = "update_pipeline_status"
    for block in (None, {"to_stage_id": "aaaaaaaa-0000-4000-8000-000000000002"}):
        step["action_update_pipeline_status"] = block
        with pytest.raises(PlanError) as e:
            _build(spec)
        assert str(e.value) == expected


def test_long_api_name_not_mistaken_for_uuid(patch_live_lookups):
    """Regression: strings ≥30 chars used to be passed through as if they
    were UUIDs; now anything that doesn't parse as a UUID resolves as a
    field reference (and fails loudly if unknown)."""
    with pytest.raises(PlanError, match="not found"):
        _build(_cfv_spec("a_long_field_api_name_well_over_thirty_characters"))


def test_trigger_order_collision_raises_at_plan_time(patch_live_lookups):
    """Two triggers with no explicit `order` both default to 0 (see
    `_build_trigger_payload`); the server only catches this on a live PUT/POST
    with `HTTP 400: triggers: Trigger orders must be sequential from 0 to
    N-1` — this must be caught statically instead, at --dry-run time."""
    spec = {
        "api_name": "trigger_order_test",
        "name": "Trigger Order Test",
        "type": "record_based",
        "target_object": "patients",
        "triggers": [
            {"trigger_type": "manual"},
            {
                "trigger_type": "activity_logged",
                "trigger_activity_logged": {"activity_type": "call"},
            },
        ],
        "steps": [],
    }
    with pytest.raises(
        PlanError, match="trigger orders must be sequential from 0 to 1"
    ):
        _build(spec)


def test_trigger_order_explicit_and_sequential_is_fine(patch_live_lookups):
    spec = {
        "api_name": "trigger_order_test",
        "name": "Trigger Order Test",
        "type": "record_based",
        "target_object": "patients",
        "triggers": [
            {"trigger_type": "manual", "order": 0},
            {
                "trigger_type": "activity_logged",
                "order": 1,
                "trigger_activity_logged": {"activity_type": "call"},
            },
        ],
        "steps": [],
    }
    payload = _build(spec)
    assert [t["order"] for t in payload["triggers"]] == [0, 1]


def test_unsupported_trigger_type_raises_with_supported_list(patch_live_lookups):
    spec = {
        "api_name": "sched_test",
        "name": "Sched Test",
        "type": "global",
        "triggers": [
            {
                "trigger_type": "email_link_clicked",
                "order": 0,
                "trigger_email_link_clicked": {"email_template_name": "Welcome"},
            }
        ],
        "steps": [],
    }
    with pytest.raises(
        PlanError, match="trigger type 'email_link_clicked' not yet supported"
    ):
        _build(spec)


def test_trigger_schedule(patch_live_lookups):
    """schedule trigger: wire shape is flat and matches the read shape
    exactly (rrule, is_advanced) — confirmed live against a real global
    automation's recurring trigger (2026-07-22)."""
    spec = {
        "api_name": "schedule_trigger_test",
        "name": "Schedule Trigger Test",
        "type": "global",
        "triggers": [
            {
                "trigger_type": "schedule",
                "order": 1,
                "trigger_schedule": {
                    "rrule": "DTSTART:20260801T120000Z\nRRULE:FREQ=DAILY;INTERVAL=1",
                    "is_advanced": False,
                },
            }
        ],
        "steps": [],
    }
    payload = _build(spec)
    schedule_trigger = next(t for t in payload["triggers"] if t["type"] == "schedule")
    assert schedule_trigger["trigger_schedule"] == {
        "rrule": "DTSTART:20260801T120000Z\nRRULE:FREQ=DAILY;INTERVAL=1",
        "is_advanced": False,
    }


def _email_received_spec(block: dict | None) -> dict:
    trigger: dict = {"trigger_type": "email_received", "order": 1}
    goal_trigger: dict = {"trigger_type": "email_received"}
    if block is not None:
        trigger["trigger_email_received_from_contact"] = block
        goal_trigger["trigger_email_received_from_contact"] = block
    return {
        "api_name": "email_received_test",
        "name": "Email Received Test",
        "type": "record_based",
        "target_object": "client_client",
        "triggers": [trigger],
        "steps": [
            {
                "key": "g0",
                "step_type": "goal",
                "order": 0,
                "parent_key": None,
                "step_goal": {"wait_type": "never", "triggers": [goal_trigger]},
            }
        ],
    }


def _email_received_blocks(payload: dict) -> tuple[dict, dict]:
    top = next(t for t in payload["triggers"] if t["type"] == "email_received")
    (goal,) = payload["steps"][0]["step_goal"]["triggers"]
    assert "trigger_email_received" not in top
    assert "trigger_email_received" not in goal
    return (
        top["trigger_email_received_from_contact"],
        goal["trigger_email_received_from_contact"],
    )


@pytest.mark.parametrize(
    "block, wire",
    [
        # Omitted entirely: the server requires receiving_inbox, and `any` is
        # the UI default.
        (None, {"receiving_inbox": "any"}),
        ({}, {"receiving_inbox": "any"}),
        ({"receiving_inbox": "any"}, {"receiving_inbox": "any"}),
        (
            {
                "receiving_inbox": "selected_integrated_inboxes",
                "selected_integrated_inboxes": ["1cf296ff-d456-413b-80bd-dda8576ead55"],
            },
            {
                "receiving_inbox": "selected_integrated_inboxes",
                "selected_integrated_inboxes": ["1cf296ff-d456-413b-80bd-dda8576ead55"],
            },
        ),
    ],
)
def test_trigger_email_received(patch_live_lookups, block, wire):
    """email_received: the config rides under
    `trigger_email_received_from_contact`, at the top level and in a goal.
    The wire matches what saved live (2026-10-14)."""
    assert _email_received_blocks(_build(_email_received_spec(block))) == (wire, wire)


@pytest.mark.parametrize("where", ["trigger", "goal"])
def test_trigger_email_received_selected_needs_an_inbox(patch_live_lookups, where):
    empty = {
        "receiving_inbox": "selected_integrated_inboxes",
        "selected_integrated_inboxes": [],
    }
    spec = _email_received_spec(None)
    if where == "trigger":
        spec["triggers"][0]["trigger_email_received_from_contact"] = empty
    else:
        spec["steps"][0]["step_goal"]["triggers"][0][
            "trigger_email_received_from_contact"
        ] = empty
    with pytest.raises(PlanError, match="needs at least one inbox UUID"):
        _build(spec)


def test_goal_trigger_without_a_type_is_a_plan_error(patch_live_lookups):
    spec = _email_received_spec(None)
    del spec["steps"][0]["step_goal"]["triggers"][0]["trigger_type"]
    with pytest.raises(PlanError, match="goal trigger 0 has no trigger_type"):
        _build(spec)


def test_trigger_email_received_from_contact_is_not_a_type():
    """The config key's spelling is not a trigger type; the server says
    "No such trigger_type" (confirmed live 2026-10-14)."""
    spec = _email_received_spec(None)
    spec["triggers"][0]["trigger_type"] = "email_received_from_contact"
    with pytest.raises(ValueError, match="unknown trigger_type.*'email_received'"):
        AutomationDef.model_validate(spec)


_PROSPECTING = "aaaaaaaa-0000-4000-8000-000000000001"
_NEGOTIATION = "aaaaaaaa-0000-4000-8000-000000000002"
_CLOSED_WON = "aaaaaaaa-0000-4000-8000-000000000003"


def _stage_spec(block: dict | None, target: str | None = "deals") -> dict:
    trigger: dict = {"trigger_type": "stage_updated", "order": 1}
    if block is not None:
        trigger["trigger_stage_updated"] = block
    spec: dict = {
        "api_name": "stage_updated_test",
        "name": "Stage Updated Test",
        "type": "record_based" if target else "global",
        "triggers": [trigger],
        "steps": [],
    }
    if target:
        spec["target_object"] = target
    return spec


def _stage_trigger(payload: dict) -> dict:
    return next(t for t in payload["triggers"] if t["type"] == "stage_updated")


@pytest.mark.parametrize(
    "block, wire, description",
    [
        (
            {"from_stage": "negotiation", "to_stage": "Closed Won"},
            {"from_stage": _NEGOTIATION, "to_stage": _CLOSED_WON},
            "Stage Update from 'Negotiation' to 'Closed Won'",
        ),
        (
            {"to_stage": "Closed Won"},
            {"from_stage": None, "to_stage": _CLOSED_WON},
            "Stage Update from 'Any Stage' to 'Closed Won'",
        ),
        (
            {"from_stage": None, "to_stage": None, "fire_on_create": True},
            {"from_stage": None, "to_stage": None, "fire_on_create": True},
            "Stage Update from 'Any Stage' to 'Any Stage'",
        ),
        (
            {"from_stage": _PROSPECTING, "to_stage": _NEGOTIATION},
            {"from_stage": _PROSPECTING, "to_stage": _NEGOTIATION},
            "Stage Update from 'Prospecting' to 'Negotiation'",
        ),
    ],
)
def test_trigger_stage_updated(patch_live_lookups, block, wire, description):
    """Names resolve to stage UUIDs, null or omitted is Any Stage, and the
    description is the one the UI writes. Both stage keys are always sent,
    and `stage_field` never is (confirmed live 2026-10-30)."""
    trigger = _stage_trigger(_build(_stage_spec(block)))
    assert trigger["trigger_stage_updated"] == {"fire_on_create": False, **wire}
    assert trigger["description"] == description


@pytest.mark.parametrize(
    "given, expected",
    [
        ("Deal won", "Deal won"),
        ("Stage Updated", "Stage Update from 'Any Stage' to 'Negotiation'"),
        (
            "Stage Update from 'Any Stage' to 'Closed Won'",
            "Stage Update from 'Any Stage' to 'Negotiation'",
        ),
    ],
)
def test_trigger_stage_updated_description(patch_live_lookups, given, expected):
    """A written description is kept. The server's default and the UI's text
    are rewritten for the stages sent, so a spec copied from a read and then
    given a new stage isn't labelled with the old one."""
    spec = _stage_spec({"to_stage": "Negotiation"})
    spec["triggers"][0]["description"] = given
    assert _stage_trigger(_build(spec))["description"] == expected


@pytest.mark.parametrize(
    "target, block, message",
    [
        (
            "deals",
            {"to_stage": "Lost"},
            "trigger 'trigger.stage_updated.1': stage 'Lost' isn't a stage of "
            "'Deals'. Stages: Prospecting, Negotiation, Closed Won",
        ),
        (
            "deals",
            {"from_stage": "fe19470a-9e23-4be6-871a-f6ad10f244f6"},
            "trigger 'trigger.stage_updated.1': stage "
            "'fe19470a-9e23-4be6-871a-f6ad10f244f6' isn't a stage of 'Deals'. "
            "Stages: Prospecting, Negotiation, Closed Won",
        ),
        (
            "encounters",
            {"to_stage": "Closed Won"},
            "trigger 'trigger.stage_updated.1': stage_updated needs a pipeline "
            "object, and 'encounters' isn't one.",
        ),
        (
            None,
            {},
            "trigger 'trigger.stage_updated.1': stage_updated needs a pipeline "
            "object, and the automation has no target_object.",
        ),
    ],
)
def test_trigger_stage_updated_refusals(patch_live_lookups, target, block, message):
    with pytest.raises(PlanError) as e:
        _build(_stage_spec(block, target))
    assert str(e.value) == message


def test_trigger_stage_updated_stage_field_is_refused(patch_live_lookups):
    with pytest.raises(PlanError, match="stage_field would be silently dropped"):
        _build(_stage_spec({"stage_field": "deals.stage"}))


def _stage_goal(to_stage: str) -> dict:
    return {
        "key": "wait_won",
        "step_type": "goal",
        "step_goal": {
            "wait_type": "never",
            "triggers": [
                {
                    "key": "won",
                    "trigger_type": "stage_updated",
                    "trigger_stage_updated": {"to_stage": to_stage},
                }
            ],
        },
    }


def test_goal_trigger_stage_updated_resolves_by_name(patch_live_lookups):
    spec = _stage_spec({})
    spec["steps"] = [{**_stage_goal("closed won"), "order": 0, "parent_key": None}]
    (goal,) = _build(spec)["steps"][0]["step_goal"]["triggers"]
    assert goal["trigger_stage_updated"] == {
        "from_stage": None,
        "to_stage": _CLOSED_WON,
        "fire_on_create": False,
    }
    assert goal["description"] == "Stage Update from 'Any Stage' to 'Closed Won'"
    spec["steps"][0]["step_goal"]["triggers"][0]["trigger_stage_updated"] = {
        "to_stage": "Lost"
    }
    with pytest.raises(PlanError, match="step 'wait_won': trigger 'won': stage 'Lost'"):
        _build(spec)


def test_steps_add_and_edit_goal_stage_updated_by_name(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step, normalize_step_patch

    wire = build_wire_step(_stage_goal("Negotiation"), _LIVE_PAYLOAD, "deals")
    (goal,) = wire["step_goal"]["triggers"]
    assert goal["trigger_stage_updated"]["to_stage"] == _NEGOTIATION
    # `steps get` → change the stage → `steps edit`: the read's label follows.
    goal["trigger_stage_updated"]["to_stage"] = "Closed Won"
    patch = normalize_step_patch(dict(wire), "wait_won", "goal", _LIVE_PAYLOAD, "deals")
    (goal,) = patch["step_goal"]["triggers"]
    assert goal["trigger_stage_updated"]["to_stage"] == _CLOSED_WON
    assert goal["description"] == "Stage Update from 'Any Stage' to 'Closed Won'"
    with pytest.raises(
        PlanError,
        match="step 'wait_won': trigger 'won': stage_updated needs a pipeline",
    ):
        build_wire_step(_stage_goal("Negotiation"), _LIVE_PAYLOAD, "encounters")
    with pytest.raises(PlanError, match="step 'wait_won': trigger 'won': stage 'Lost'"):
        normalize_step_patch(
            {"step_goal": _stage_goal("Lost")["step_goal"]},
            "wait_won",
            "goal",
            _LIVE_PAYLOAD,
            "deals",
        )


def test_diff_stage_updated_spec_matches_its_live_read(patch_live_lookups, monkeypatch):
    """A by-name spec diffs clean against the read of what it created."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/activity_logged_schedule_activity.raw.json")
    raw["custom_object"] = {**raw["custom_object"], "name": "deals"}
    manual = next(t for t in raw["triggers"] if t["trigger_type"] == "manual")
    stage = {
        "id": "2b0c3c4e-55a1-4a43-9d3a-6f1e0c1d2e3f",
        "order": 1,
        "description": "Stage Update from 'Any Stage' to 'Closed Won'",
        "user_description": "",
        "trigger_type": "stage_updated",
        "trigger_stage_updated": {
            "from_stage": None,
            "to_stage": _CLOSED_WON,
            "fire_on_create": False,
        },
        "stats": {"number_completed": 0},
    }
    raw["triggers"] = [manual, stage]
    raw["steps"] = []
    monkeypatch.setattr(
        ma, "get_automation", lambda api: {"id": raw["id"], "raw": raw, **raw}
    )
    monkeypatch.setattr(
        ma, "list_automations", lambda: [{"api_name": raw["api_name"], "id": raw["id"]}]
    )
    spec = {
        **_stage_spec({"to_stage": "Closed Won"}),
        "api_name": raw["api_name"],
        "name": raw["name"],
    }
    spec["triggers"][0]["id"] = stage["id"]
    spec["triggers"].insert(
        0,
        {
            "trigger_type": "manual",
            "order": 0,
            "id": manual["id"],
            "description": manual["description"],
        },
    )
    assert [d for d in diff_automation(spec)["diff"] if "trigger" in d["path"]] == []


def test_unsupported_step_type_raises_with_supported_list(patch_live_lookups):
    spec = {
        "api_name": "dsa_test",
        "name": "DSA Test",
        "type": "global",
        "steps": [
            {
                "key": "s1",
                "step_type": "delete_scheduled_activity",
                "order": 0,
                "parent_key": None,
            }
        ],
    }
    with pytest.raises(PlanError, match="step type 'delete_scheduled_activity'"):
        _build(spec)


# ---------------------------------------------------------------------------
# code_step output translation
# ---------------------------------------------------------------------------


def _code_step_related_output_spec(**output_overrides: object) -> dict:
    output = {
        "name": "initial_index",
        "output_type": "related_field",
        "field": "13392cb9-25f5-4d7c-beb3-0ee01fe4b9b6",
        "related_field": "12d46c25-6a6b-47fb-851f-8b3e24c7fee1",
        "conflict_resolution": "overwrite",
    }
    output.update(output_overrides)
    return {
        "api_name": "code_step_related_output_test",
        "name": "Code Step Related Output Test",
        "type": "global",
        "steps": [
            {
                "key": "s1",
                "step_type": "code_step",
                "order": 0,
                "parent_key": None,
                "action_code_step": {
                    "script": "outputs.initial_index = '1'",
                    "outputs": [output],
                },
            }
        ],
    }


def test_code_step_related_field_output_translates_ids(patch_live_lookups):
    """A code_step output_type of 'related_field' round-trips: `kizen
    automations steps get` already reads this shape back for live steps, so
    the write side must accept it too (was previously unimplemented — every
    output_type but 'field'/'variable' silently dropped `field`/`related_field`,
    and the server 400s on the resulting empty output)."""
    payload = _build(_code_step_related_output_spec())
    (step,) = payload["steps"]
    (output,) = step["action_code_step"]["outputs"]
    assert output["field"] == {"id": "13392cb9-25f5-4d7c-beb3-0ee01fe4b9b6"}
    assert output["related_field"] == {"id": "12d46c25-6a6b-47fb-851f-8b3e24c7fee1"}
    assert output["conflict_resolution"] == "overwrite"


def test_code_step_related_field_output_requires_field(patch_live_lookups):
    spec = _code_step_related_output_spec()
    spec["steps"][0]["action_code_step"]["outputs"][0].pop("field")
    with pytest.raises(PlanError, match="has no `field`"):
        _build(spec)


def test_code_step_related_field_output_requires_related_field(patch_live_lookups):
    spec = _code_step_related_output_spec()
    spec["steps"][0]["action_code_step"]["outputs"][0].pop("related_field")
    with pytest.raises(PlanError, match="has no `related_field`"):
        _build(spec)


def test_code_step_errors_keep_their_prefix(patch_live_lookups):
    spec = _code_step_related_output_spec()
    output = spec["steps"][0]["action_code_step"]["outputs"][0]
    output.pop("field")
    with pytest.raises(
        PlanError,
        match=rf"^step 's1': code_step output '{output['name']}' is type 'related_field'",
    ):
        _build(spec)


# ---------------------------------------------------------------------------
# code_step input from a record variable's field
# ---------------------------------------------------------------------------

_PATIENT_MRN = "db489b3e-a880-41f7-90b9-312b8cfdd02b"


def _record_field_input(**overrides: object) -> dict:
    return {
        "name": "mrn",
        "input_type": "entity_variable_field",
        "variable_name": "patient",
        "field_ref": "patients.mrn",
        **overrides,
    }


def _record_field_spec(inp: dict, **variable: object) -> dict:
    declared = {
        "name": "patient",
        "data_type": "entity",
        "data_subtype": "patients",
        **variable,
    }
    return {
        "api_name": "record_field_input",
        "name": "Record Field Input",
        "type": "record_based",
        "target_object": "encounters",
        "steps": [
            {
                "key": "init",
                "step_type": "initialize_variable",
                "order": 0,
                "parent_key": None,
                "action_initialize_variable": {"variable": declared, "sources": []},
            },
            {
                "key": "run",
                "step_type": "code_step",
                "order": 1,
                "parent_key": "init",
                "action_code_step": {"script": "pass", "inputs": [inp]},
            },
        ],
    }


@pytest.mark.parametrize("ref", ["patients.mrn", "mrn", _PATIENT_MRN])
def test_code_step_reads_a_record_variable_field(patch_live_lookups, ref):
    """Kizen saves this shape (confirmed live 2026-12-22). A bare name is a
    field of the variable's object, not of the automation's."""
    payload = _build(_record_field_spec(_record_field_input(field_ref=ref)))
    assert payload["steps"][1]["action_code_step"]["inputs"] == [
        {
            "name": "mrn",
            "input_type": "entity_variable_field",
            "variable": {"name": "patient"},
            "field": {"id": _PATIENT_MRN},
        }
    ]


@pytest.mark.parametrize("ref", ["patients.mrn", _PATIENT_MRN], ids=["ref", "uuid"])
@pytest.mark.parametrize(
    "variable, problem",
    [
        (
            {"name": "other"},
            "variable 'patient' isn't declared by an initialize_variable step",
        ),
        (
            {"data_type": "string", "data_subtype": None},
            "variable 'patient' must hold one record; it is declared as string",
        ),
        (
            {"is_array": True},
            "variable 'patient' must hold one record; it is declared as entity array",
        ),
    ],
    ids=["undeclared", "not-a-record", "array"],
)
def test_record_variable_field_input_needs_a_single_record_variable(
    patch_live_lookups, ref, variable, problem
):
    spec = _record_field_spec(_record_field_input(field_ref=ref), **variable)
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == f"step 'run': code_step input 'mrn': {problem}"


def test_record_variable_field_input_refuses_another_objects_field(patch_live_lookups):
    spec = _record_field_spec(
        _record_field_input(field_ref="encounters.encounter_priority")
    )
    with pytest.raises(PlanError, match="isn't on the object variable 'patient' holds"):
        _build(spec)


@pytest.mark.parametrize("missing", ["variable_name", "field_ref"])
def test_record_variable_field_input_needs_both_keys(patch_live_lookups, missing):
    with pytest.raises(PlanError, match="needs both variable_name and field_ref"):
        _build(_record_field_spec(_record_field_input(**{missing: None})))


_RECORD_FIELD_RAW = "automations/code_step_record_variable_field.raw.json"


def test_record_variable_field_input_survives_a_live_read():
    from kizen_builder.translate import live_to_payload

    step = live_to_payload(load_fixture(_RECORD_FIELD_RAW))["steps"][-1]
    assert step["action_code_step"]["inputs"] == [
        {
            "name": "note_text",
            "input_type": "entity_variable_field",
            "variable": {"name": "found_record"},
            "field": {"id": "e7f1ddd1-7861-4328-94b3-1f9008c81f24"},
            "data_type": "string",
            "is_list": False,
        }
    ]


@pytest.mark.parametrize(
    "side, key, value, message",
    [
        (
            "inputs",
            "input_type",
            "added_later",
            "code_step input 'note_text' has input_type 'added_later'",
        ),
        (
            "outputs",
            "output_type",
            "entity_variable_field",
            "code_step output 'result' has output_type 'entity_variable_field'",
        ),
    ],
    ids=["input", "output"],
)
def test_an_unknown_live_binding_type_stops_the_read(side, key, value, message):
    from kizen_builder.translate import live_to_payload

    raw = load_fixture(_RECORD_FIELD_RAW)
    raw["steps"][-1]["action_code_step"][side][0][key] = value
    with pytest.raises(PlanError) as e:
        live_to_payload(raw)
    assert "step '" in str(e.value)
    assert message in str(e.value)


@pytest.mark.parametrize(
    "ref, variable, message",
    [
        ("nope", {}, "field 'nope' not found on 'patients'"),
        ("mrn", {"data_subtype": None}, "variable 'patient' has no object"),
    ],
    ids=["no-field", "no-object"],
)
def test_record_variable_field_lookup_errors_name_the_input(
    patch_live_lookups, ref, variable, message
):
    spec = _record_field_spec(_record_field_input(field_ref=ref), **variable)
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value).startswith(f"step 'run': code_step input 'mrn': {message}")


# ---------------------------------------------------------------------------
# plugin_code_step
# ---------------------------------------------------------------------------

PLUGIN_SPEC = {
    "api_name": "plugin_code_steps",
    "name": "Plugin Code Steps",
    "type": "record_based",
    "target_object": "client_client",
    "steps": [
        {
            "key": "summarize",
            "step_type": "plugin_code_step",
            "order": 0,
            "parent_key": None,
            "action_plugin_code_step": {
                "plugin_app_api_name": "example_plugin",
                "action_step_api_name": "summarize_records",
                "inputs": [
                    {
                        "name": "heading",
                        "input_type": "field",
                        "field_ref": "client_client.first_name",
                        "data_type": "string",
                        "is_list": False,
                    },
                    {
                        "name": "prior",
                        "input_type": "variable",
                        "variable_name": "context_text",
                    },
                ],
                "outputs": [
                    {
                        "name": "context",
                        "output_type": "field",
                        "field_ref": "client_client.last_name",
                        "conflict_resolution": "update_if_blank",
                    },
                    {
                        "name": "records_json",
                        "output_type": "variable",
                        "variable_name": "context_text",
                    },
                ],
                "secrets": ["business_id"],
            },
        },
        {
            "key": "convert",
            "step_type": "plugin_code_step",
            "order": 1,
            "parent_key": "summarize",
            "action_plugin_code_step": {
                "plugin_app_api_name": "example_plugin_preview_some_branch",
                "action_step_api_name": "convert_to_pdf",
                "notify_plugin_developer_on_failure": True,
            },
        },
    ],
}


def _plugin_spec(**block_overrides: object) -> dict:
    spec = json.loads(json.dumps(PLUGIN_SPEC))
    spec["steps"][0]["action_plugin_code_step"].update(block_overrides)
    return spec


def test_plugin_code_step_builds_the_wire_block(patch_live_lookups):
    """Wire shape confirmed live 2026-10-05 and 2026-10-14: both api names
    verbatim, no plugin-app id, code_step-shaped inputs/outputs, secrets
    as `[{name}]`."""
    first, second = _build(PLUGIN_SPEC)["steps"]
    assert first["action_plugin_code_step"] == {
        "plugin_app_api_name": "example_plugin",
        "action_step_api_name": "summarize_records",
        "notify_plugin_developer_on_failure": False,
        "preview_user_id": None,
        "secrets": [{"name": "business_id"}],
        "inputs": [
            {
                "name": "heading",
                "input_type": "field",
                "field": {"id": "321de730-826e-46fc-b507-533fb5386701"},
                "data_type": "string",
                "is_list": False,
            },
            {
                "name": "prior",
                "input_type": "variable",
                "variable": {"name": "context_text"},
            },
        ],
        "outputs": [
            {
                "name": "context",
                "output_type": "field",
                "field": {"id": "27d03bf6-ac68-4e68-a0d1-9b0858dc19f9"},
                "conflict_resolution": "update_if_blank",
            },
            {
                "name": "records_json",
                "output_type": "variable",
                "variable": {"name": "context_text"},
            },
        ],
    }
    assert second["action_plugin_code_step"] == {
        "plugin_app_api_name": "example_plugin_preview_some_branch",
        "action_step_api_name": "convert_to_pdf",
        "notify_plugin_developer_on_failure": True,
        "preview_user_id": None,
        "secrets": [],
        "inputs": [],
        "outputs": [],
    }


def test_plugin_code_step_install_config_input_carries_no_source(patch_live_lookups):
    """`business_plugin_config` has no key of its own on the wire, and the
    UI-built read of one carries only nulls for the other sources."""
    spec = _plugin_spec(
        inputs=[
            {
                "name": "settings",
                "input_type": "business_plugin_config",
                "data_type": "string",
                "is_list": False,
            }
        ]
    )
    (inp,) = _build(spec)["steps"][0]["action_plugin_code_step"]["inputs"]
    assert inp == {
        "name": "settings",
        "input_type": "business_plugin_config",
        "data_type": "string",
        "is_list": False,
    }


def test_code_step_still_rejects_install_config_input():
    spec = {
        "api_name": "code_only",
        "name": "Code Only",
        "type": "global",
        "steps": [
            {
                "key": "s1",
                "step_type": "code_step",
                "order": 0,
                "parent_key": None,
                "action_code_step": {
                    "script": "pass",
                    "inputs": [
                        {"name": "settings", "input_type": "business_plugin_config"}
                    ],
                },
            }
        ],
    }
    with pytest.raises(ValueError) as exc:
        AutomationDef.model_validate(spec)
    message = str(exc.value)
    for valid in ("'field'", "'variable'", "'related_field'", "'static_value'"):
        assert valid in message


def test_plugin_code_step_rejects_a_plugin_app_id(patch_live_lookups):
    """LLM steps take `business_plugin_app_id`; plugin steps don't, and the
    server would drop it."""
    spec = _plugin_spec(business_plugin_app_id="11111111-1111-1111-1111-111111111111")
    with pytest.raises(
        PlanError, match="business_plugin_app_id would be silently dropped"
    ):
        _build(spec)


def test_plugin_code_step_requires_the_step_api_name():
    spec = _plugin_spec()
    del spec["steps"][0]["action_plugin_code_step"]["action_step_api_name"]
    with pytest.raises(ValueError, match="action_step_api_name"):
        AutomationDef.model_validate(spec)


def test_plugin_code_step_errors_name_the_step_type(patch_live_lookups):
    spec = _plugin_spec(inputs=[{"name": "file", "input_type": "field"}])
    with pytest.raises(
        PlanError,
        match="plugin_code_step input 'file' is type 'field' but has no "
        "field/field_ref/field_id",
    ):
        _build(spec)


def test_plugin_code_step_id_forwarded(patch_live_lookups):
    spec = json.loads(json.dumps(PLUGIN_SPEC))
    spec["steps"][0]["id"] = "plugin-step-uuid-123"
    first, second = _build(spec)["steps"]
    assert first["id"] == "plugin-step-uuid-123"
    assert "id" not in second


def _reproduced_plugin_spec(raw: dict) -> dict:
    """The captured plugin-step automation as a spec that names every step
    by its live id."""
    steps = sorted(raw["steps"], key=lambda s: s["order"])
    keys = ["init", "with_fields", "with_variable"]
    return {
        "api_name": raw["api_name"],
        "name": raw["name"],
        "type": "record_based",
        "target_object": "client_client",
        "triggers": [
            {
                "trigger_type": "manual",
                "order": 0,
                "id": raw["triggers"][0]["id"],
                "description": raw["triggers"][0]["description"],
            }
        ],
        "steps": [
            {
                "key": key,
                "id": step["id"],
                "step_type": step["step_type"],
                "order": step["order"],
                "parent_key": keys[i - 1] if i else None,
                "description": step["description"],
                "action_on_failure": step["action_on_failure"],
                _block_field_for(step["step_type"]): step[
                    _block_field_for(step["step_type"])
                ],
            }
            for i, (key, step) in enumerate(zip(keys, steps, strict=True))
        ],
    }


def test_diff_automation_reproduced_plugin_spec_has_no_plugin_step_lines(
    patch_live_lookups,
):
    """The diff isn't empty: the stub object's id, error_notification_email
    and initialize_variable read keys show up, as they do without plugin
    steps (00-inbox/automation-diff-shows-read-only-trigger-keys.md)."""
    raw = load_fixture("automations/plugin_code_steps.raw.json")
    spec = _reproduced_plugin_spec(raw)
    steps = raw["steps"]
    plugin_ids = {s["id"][:8] for s in steps if s["step_type"] == "plugin_code_step"}
    assert len(plugin_ids) == 2
    step_paths = [
        d["path"].split(".")[1]
        for d in diff_automation(spec)["diff"]
        if d["path"].startswith("steps.")
    ]
    assert not [p for p in step_paths if p in plugin_ids or p.startswith("new:")]


_PREVIEW_USER = "44444444-4444-4444-4444-444444444444"
_OTHER_USER = "55555555-5555-5555-5555-555555555555"


def test_plugin_code_step_sends_its_preview_user(patch_live_lookups):
    first, second = _build(_plugin_spec(preview_user_id=_PREVIEW_USER))["steps"]
    assert first["action_plugin_code_step"]["preview_user_id"] == _PREVIEW_USER
    assert second["action_plugin_code_step"]["preview_user_id"] is None


def _pinned_update_spec(raw: dict) -> dict:
    """`_reproduced_plugin_spec` with the step-level keys update keeps set
    as live, and the preview keys left out of every block."""
    spec = json.loads(json.dumps(_reproduced_plugin_spec(raw)))
    for step, live in zip(spec["steps"], raw["steps"], strict=True):
        step.update(_live_step_keys(live))
        for key in ("preview_user_id", "preview_user", "preview_missing_message"):
            (step.get("action_plugin_code_step") or {}).pop(key, None)
    return spec


@pytest.fixture
def pinned_plugin_live(monkeypatch, patch_live_lookups):
    """The captured plugin-step automation, its first plugin step pinned to a
    preview, read as Kizen returns it."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/plugin_code_steps.raw.json")
    for step in raw["steps"]:
        if step["step_type"] == "plugin_code_step":
            step["action_plugin_code_step"].update(
                preview_user_id=None, preview_user=None, preview_missing_message=None
            )
    first = _plugin_steps(raw)[0]
    first["action_plugin_code_step"].update(
        preview_user_id=_PREVIEW_USER,
        preview_user={"id": _PREVIEW_USER, "display_name": "Example User"},
    )
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _plugin_steps(raw_or_payload: dict) -> list[dict]:
    return [
        s
        for s in sorted(raw_or_payload["steps"], key=lambda s: s["order"])
        if s.get("step_type", s.get("type")) == "plugin_code_step"
    ]


def _preview_users(payload: dict) -> list:
    return [
        s["action_plugin_code_step"]["preview_user_id"] for s in _plugin_steps(payload)
    ]


@pytest.mark.parametrize(
    "spec_block, sent, kept",
    [
        ({}, _PREVIEW_USER, True),
        ({"preview_user_id": None}, None, False),
        ({"preview_user_id": _OTHER_USER}, _OTHER_USER, False),
    ],
)
def test_update_keeps_a_live_preview_user_the_spec_leaves_out(
    pinned_plugin_live, spec_block, sent, kept
):
    """Before 2026-11-11 ``update`` refused an automation with a pinned step."""
    spec = _pinned_update_spec(pinned_plugin_live)
    pinned = spec["steps"][1]
    pinned["action_plugin_code_step"].update(spec_block)
    (op,) = plan_update_automation(spec).operations
    assert _preview_users(op.payload) == [sent, None]
    assert (pinned["key"] in op.preview.get("keeps_live", [])) is kept


def test_update_new_plugin_step_keeps_no_preview_user(pinned_plugin_live):
    spec = _pinned_update_spec(pinned_plugin_live)
    del spec["steps"][1]["id"]
    (op,) = plan_update_automation(spec).operations
    assert _preview_users(op.payload) == [None, None]


@pytest.mark.parametrize(
    "spec_block, sent, kept",
    [
        ({}, [{"name": "business_id"}], True),
        ({"secrets": []}, [], False),
        ({"secrets": ["other"]}, [{"name": "other"}], False),
    ],
)
def test_update_keeps_live_plugin_step_secrets_the_spec_leaves_out(
    pinned_plugin_live, spec_block, sent, kept
):
    """A PUT without them clears them (confirmed live 2026-12-22)."""
    spec = _pinned_update_spec(pinned_plugin_live)
    step = spec["steps"][2]
    step["action_plugin_code_step"].pop("secrets", None)
    step["action_plugin_code_step"].update(spec_block)
    (op,) = plan_update_automation(spec).operations
    assert _plugin_steps(op.payload)[1]["action_plugin_code_step"]["secrets"] == sent
    assert (step["key"] in op.preview.get("keeps_live", [])) is kept


def test_update_fills_declared_secrets_only_on_a_new_plugin_step(
    pinned_plugin_live, monkeypatch
):
    from kizen_builder.tools.planners.automations import LiveContext

    bootstrap = load_fixture("business_apps/bootstrap.json")
    bootstrap["example_plugin"]["automation_action_configs"][0]["secrets"] = ["key"]
    monkeypatch.setattr(LiveContext, "plugin_installs", lambda self: bootstrap)
    monkeypatch.setattr(
        LiveContext, "integration_secret_names", lambda self: {"example_plugin__key"}
    )
    for live in _plugin_steps(pinned_plugin_live):
        live["action_plugin_code_step"].update(preview_user_id=None, secrets=[])

    def planned(new: bool) -> tuple[list, dict]:
        spec = _pinned_update_spec(pinned_plugin_live)
        for step in spec["steps"][1:]:
            step["action_plugin_code_step"].pop("secrets", None)
        if new:
            del spec["steps"][2]["id"]
        (op,) = plan_update_automation(spec).operations
        steps = _plugin_steps(op.payload)
        return [s["action_plugin_code_step"]["secrets"] for s in steps], op.preview

    secrets, preview = planned(new=False)
    assert secrets == [[], []]
    assert not [d for d in preview.get("defaults", []) if "secrets" in d]
    secrets, preview = planned(new=True)
    assert secrets == [[], [{"name": "example_plugin__key"}]]
    assert [d for d in preview["defaults"] if "secrets" in d] == [
        "step 'with_variable' secrets: 'example_plugin__key' (its app declares them)"
    ]


@pytest.mark.parametrize("change", ["step", "app", "type"])
def test_update_fills_a_plugin_step_that_now_runs_another(
    pinned_plugin_live, monkeypatch, change
):
    """Its old secrets are the old step's: neither what the new one reads nor
    its app's to see."""
    from kizen_builder.tools.planners.automations import LiveContext

    bootstrap = load_fixture("business_apps/bootstrap.json")
    bootstrap["example_plugin"]["automation_action_configs"][0]["secrets"] = ["key"]
    monkeypatch.setattr(LiveContext, "plugin_installs", lambda self: bootstrap)
    monkeypatch.setattr(
        LiveContext, "integration_secret_names", lambda self: {"example_plugin__key"}
    )
    spec = _pinned_update_spec(pinned_plugin_live)
    step = spec["steps"][2]
    step["action_plugin_code_step"].pop("secrets", None)
    live = next(s for s in pinned_plugin_live["steps"] if s["id"] == step["id"])
    if change == "type":
        live["step_type"] = "code_step"
        block = live.pop("action_plugin_code_step")
        live["action_code_step"] = {
            "script": "x = 1",
            "runtime": "python-3-13",
            "inputs": [],
            "outputs": [],
            "secrets": block["secrets"],
        }
    else:
        key = {"step": "action_step_api_name", "app": "plugin_app_api_name"}[change]
        live["action_plugin_code_step"][key] = "another"

    filled = [{"name": "example_plugin__key"}]
    (op,) = plan_update_automation(spec).operations
    assert _plugin_steps(op.payload)[1]["action_plugin_code_step"]["secrets"] == filled
    assert step["key"] not in op.preview.get("keeps_live", [])
    assert [d for d in op.preview["defaults"] if "secrets" in d] == [
        "step 'with_variable' secrets: 'example_plugin__key' (its app declares them)"
    ]
    assert "example_plugin__key" in str(diff_automation(spec)["diff"])


def test_update_leaves_a_live_pinned_step_that_now_runs_another_unfilled(
    pinned_plugin_live, monkeypatch
):
    from kizen_builder.tools.planners.automations import LiveContext

    bootstrap = load_fixture("business_apps/bootstrap.json")
    bootstrap["example_plugin"]["automation_action_configs"][0]["secrets"] = ["key"]
    monkeypatch.setattr(LiveContext, "plugin_installs", lambda self: bootstrap)
    spec = _pinned_update_spec(pinned_plugin_live)
    spec["steps"][1]["action_plugin_code_step"].pop("secrets", None)
    live = _plugin_steps(pinned_plugin_live)[0]["action_plugin_code_step"]
    live["action_step_api_name"] = "another"
    (op,) = plan_update_automation(spec).operations
    assert _preview_users(op.payload)[0] == _PREVIEW_USER
    assert _plugin_steps(op.payload)[0]["action_plugin_code_step"]["secrets"] == []


def test_live_to_payload_drops_a_deleted_secret():
    """Naming one is a 400 (confirmed live 2026-12-22)."""
    from kizen_builder.translate import dropped_secret_warnings, live_to_payload

    raw = load_fixture("automations/plugin_code_steps.raw.json")
    live = _plugin_steps(raw)[1]
    live["action_plugin_code_step"]["secrets"].append(
        {"id": "s-2", "name": "gone", "deleted": True}
    )
    payload = live_to_payload(raw)
    step = _plugin_steps(payload)[1]
    assert step["action_plugin_code_step"]["secrets"] == [{"name": "business_id"}]
    assert dropped_secret_warnings(raw, payload["steps"]) == [
        f"step '{step['key']}': secret 'gone' was deleted from the business, so a "
        "write leaves it out."
    ]
    payload["steps"].remove(step)
    assert dropped_secret_warnings(raw, payload["steps"]) == []


@pytest.mark.parametrize(
    "spec_block, sent, kept",
    [({}, [{"name": "kept"}], True), ({"secrets": []}, [], False)],
)
def test_update_keeps_live_code_step_secrets_the_spec_leaves_out(
    patch_live_lookups, monkeypatch, spec_block, sent, kept
):
    """A secret deleted from the business isn't sent back: Kizen 400s the
    name, "Object does not exist." (confirmed live 2026-12-22)."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/plugin_code_steps.raw.json")
    base = _reproduced_plugin_spec(raw)
    live = {
        **_plugin_steps(raw)[0],
        "step_type": "code_step",
        "parent_key": None,
        "parent": None,
        "order": 0,
        "action_code_step": {
            "script": "x = 1",
            "runtime": "python-3-13",
            "inputs": [],
            "outputs": [],
            "secrets": [
                {"id": "s-1", "name": "kept", "deleted": False},
                {"id": "s-2", "name": "gone", "deleted": True},
            ],
        },
    }
    live.pop("action_plugin_code_step")
    raw["steps"] = [live]
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    monkeypatch.setattr(
        ma.LiveContext, "integration_secret_names", lambda self: {"kept"}
    )
    base["steps"] = [
        {
            "key": "code",
            "id": live["id"],
            "step_type": "code_step",
            "order": 0,
            "parent_key": None,
            **_live_step_keys(live),
            "action_code_step": {"script": "x = 1", **spec_block},
        }
    ]
    (op,) = plan_update_automation(base).operations
    assert op.payload["steps"][0]["action_code_step"]["secrets"] == sent
    assert ("code" in op.preview.get("keeps_live", [])) is kept
    line = (
        "step 'code': secret 'gone' was deleted from the business, so a write "
        "leaves it out."
    )
    assert line in op.preview["warnings"]


def test_a_recreated_secret_keeps_its_grant():
    """The step still reads it as deleted, but a write naming it is taken
    (confirmed live 2026-12-22)."""
    from kizen_builder.tools.planners.automations import mark_recreated_secrets
    from kizen_builder.translate import dropped_secret_warnings, live_to_payload

    raw = load_fixture("automations/plugin_code_steps.raw.json")
    secrets = _plugin_steps(raw)[1]["action_plugin_code_step"]["secrets"]
    mark_recreated_secrets(raw, lambda: pytest.fail("no deleted secret to look up"))
    secrets += [{"id": None, "name": n, "deleted": True} for n in ("back", "gone")]
    mark_recreated_secrets(raw, lambda: {"back", "business_id"})
    payload = live_to_payload(raw)
    assert _plugin_steps(payload)[1]["action_plugin_code_step"]["secrets"] == [
        {"name": "business_id"},
        {"name": "back"},
    ]
    (warning,) = dropped_secret_warnings(raw, payload["steps"])
    assert "'gone' was deleted" in warning


@pytest.mark.parametrize("cleared", [True, False])
def test_update_fills_a_step_moved_from_a_preview_to_the_published_app(
    pinned_plugin_live, monkeypatch, cleared
):
    from kizen_builder.tools.planners.automations import LiveContext

    bootstrap = load_fixture("business_apps/bootstrap.json")
    bootstrap["example_plugin"]["automation_action_configs"][0]["secrets"] = ["key"]
    monkeypatch.setattr(LiveContext, "plugin_installs", lambda self: bootstrap)
    monkeypatch.setattr(
        LiveContext, "integration_secret_names", lambda self: {"example_plugin__key"}
    )
    live = _plugin_steps(pinned_plugin_live)[0]["action_plugin_code_step"]
    live["secrets"] = [{"id": "s-1", "name": "by_hand", "deleted": False}]
    spec = _pinned_update_spec(pinned_plugin_live)
    block = spec["steps"][1]["action_plugin_code_step"]
    block.pop("secrets", None)
    if cleared:
        block["preview_user_id"] = None
    (op,) = plan_update_automation(spec).operations
    sent = _plugin_steps(op.payload)[0]["action_plugin_code_step"]["secrets"]
    lost = (
        "step 'with_fields': it now runs another plugin step or version, so it "
        "loses secrets 'by_hand'."
    )
    assert sent == [{"name": "example_plugin__key" if cleared else "by_hand"}]
    assert (lost in op.preview.get("warnings", [])) is cleared
    assert (lost in diff_automation(spec).get("warnings", [])) is cleared


def test_translate_carries_a_pinned_plugin_step(pinned_plugin_live):
    """`roundtrip`, `steps` edits and `activate` re-send the pin, and leave
    out the read-only preview keys."""
    from kizen_builder.translate import live_to_payload

    blocks = [
        s["action_plugin_code_step"]
        for s in _plugin_steps(live_to_payload(pinned_plugin_live))
    ]
    assert [b["preview_user_id"] for b in blocks] == [_PREVIEW_USER, None]
    assert not {"preview_user", "preview_missing_message"} & {
        k for b in blocks for k in b
    }


def test_put_rebuilds_plugin_steps_through_the_builder(monkeypatch):
    """Every `steps` verb re-PUTs the plugin steps it doesn't touch. Until
    2026-10-14 those went through `_generic_block`, which kept expanded read
    objects; the server tolerated it then (checked live), but the PUT now
    carries the same blocks a spec would build."""
    from kizen_builder.api import automations as auto_api
    from kizen_builder.tools import automations as auto_tools
    from kizen_builder.tools.planners.automations import _step_plugin_code_step

    raw = load_fixture("automations/plugin_code_steps.raw.json")
    captured: dict = {}
    monkeypatch.setattr(
        auto_api,
        "list_automations",
        lambda client: [{"api_name": raw["api_name"], "id": raw["id"]}],
    )
    monkeypatch.setattr(auto_api, "get_automation", lambda client, automation_id: raw)

    def fake_update_automation(client, automation_id, payload, last_revision=None):
        captured.update(payload)
        return {}

    monkeypatch.setattr(auto_api, "update_automation", fake_update_automation)

    def mutate(payload: dict, _raw: dict) -> dict:
        payload["steps"][0]["user_description"] = "edited"
        return {}

    auto_tools.patch_steps(raw["api_name"], mutate, execute=True)

    sent = {s["id"]: s for s in captured["steps"]}
    plugin_steps = [s for s in raw["steps"] if s["step_type"] == "plugin_code_step"]
    assert len(plugin_steps) == 2
    for step in plugin_steps:
        expected = _step_plugin_code_step(
            dict(step["action_plugin_code_step"]), None, None
        )
        assert sent[step["id"]]["action_plugin_code_step"] == expected


# ---------------------------------------------------------------------------
# graph validation (spec-level, no live state needed)
# ---------------------------------------------------------------------------


def test_duplicate_step_keys_rejected():
    spec = {
        **BRANCHING_SPEC,
        "triggers": [],
        "steps": [
            {"key": "a", "step_type": "stop_execution", "order": 0, "parent_key": None},
            {"key": "a", "step_type": "stop_execution", "order": 1, "parent_key": "a"},
        ],
    }
    with pytest.raises(ValueError, match="duplicate step keys"):
        AutomationDef.model_validate(spec)


def test_record_based_requires_target_object():
    with pytest.raises(ValueError, match="target_object"):
        AutomationDef.model_validate(
            {"api_name": "x", "name": "X", "type": "record_based"}
        )


# ---------------------------------------------------------------------------
# planner collision checks
# ---------------------------------------------------------------------------


def test_plan_create_rejects_existing_api_name(patch_live_lookups):
    spec = {
        "api_name": "form_submission",  # exists in automations/list.json
        "name": "Dupe",
        "type": "global",
        "steps": [],
    }
    with pytest.raises(PlanError, match="already exists"):
        plan_create_automation(spec)


def test_plan_update_rejects_unknown_api_name(patch_live_lookups):
    spec = {"api_name": "no_such_auto", "name": "Nope", "type": "global", "steps": []}
    with pytest.raises(PlanError, match="no automation with api_name"):
        plan_update_automation(spec)


def test_plan_update_carries_existing_uuid_and_revision(patch_live_lookups):
    autos = load_fixture("automations/list.json")
    existing = next(a for a in autos if a["api_name"] == "test_two_code_steps")
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "steps": [],
    }
    plan = plan_update_automation(spec)
    (op,) = plan.operations
    assert op.action == "update"
    assert op.existing_uuid == existing["id"]
    assert op.preview["current_revision"] == existing["revision"]


def test_plan_update_payload_is_the_full_put_body(patch_live_lookups):
    """Server-managed fields and last_revision are baked in at plan time, so
    the previewed payload is byte-for-byte what apply PUTs."""
    raw = load_fixture("automations/two_code_steps.raw.json")
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "steps": [],
    }
    plan = plan_update_automation(spec)
    (op,) = plan.operations
    assert op.payload["last_revision"] == raw["revision"]
    assert "folder_id" not in op.payload
    assert "folder" not in op.payload
    assert op.payload["priority_rank"] == raw["priority_rank"]


def test_plan_update_strips_variable_ids(patch_live_lookups):
    """Variable ids are stripped everywhere: the server recreates the
    variable set on every PUT regardless, and an id inside an
    initialize_variable step's variable definition crashes the PUT with
    HTTP 500 (observed live). Variables match by name."""
    raw = load_fixture("automations/form_submission.raw.json")
    org_match = next(v for v in raw["variables"] if v["name"] == "org_match")
    spec = {
        "api_name": "form_submission",
        "name": "Form Submission",
        "type": "global",
        "steps": [
            {
                "key": "init",
                "step_type": "initialize_variable",
                "order": 0,
                "parent_key": None,
                "action_initialize_variable": {
                    "variable": {"name": "org_match", "data_type": "string"},
                    "sources": [],
                },
            }
        ],
    }
    plan = plan_update_automation(spec)
    (op,) = plan.operations
    step = op.payload["steps"][0]
    assert "id" not in step["action_initialize_variable"]["variable"]
    assert step["action_initialize_variable"]["variable"]["name"] == org_match["name"]
    # the live variable set rides along, normalized to wire form
    # (ids and server-managed timestamps stripped)
    sent = op.payload["variables"]
    assert [v["name"] for v in sent] == [v["name"] for v in raw["variables"]]
    assert all("id" not in v and "created" not in v for v in sent)


# ---------------------------------------------------------------------------
# Webhook trigger auth: kept on update, typed, mirrored as the UI writes it
# (confirmed live 2026-10-27)
# ---------------------------------------------------------------------------

_WEBHOOK_RAW = "automations/webhook_auth_triggers.raw.json"
_SECRET_DESCRIPTIONS = {
    "partner_token": "partner token (api)",
    "partner_basic": "partner basic (api)",
}


@pytest.fixture
def webhook_live(patch_live_lookups, monkeypatch):
    """Serve the four-auth-type fixture as a live automation, with the
    integration secret descriptions the header label resolves against."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture(_WEBHOOK_RAW)
    listing = [*ma.list_automations(), {"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(
        ma.LiveContext,
        "integration_secret_description",
        lambda self, api_name: _SECRET_DESCRIPTIONS.get(api_name),
    )
    return raw


def _webhook_spec(raw: dict, *, auth: bool = False, ids: bool = True) -> dict:
    """A spec reproducing the fixture, with or without the webhook auth keys.
    With auth, headers carry no `html_value` and `secret` is the read shape."""
    unspec = {"id", "webhook_url"} | (
        set() if auth else {"auth_type", "headers", "secret"}
    )
    triggers = []
    for t in raw["triggers"]:
        spec_t = {"trigger_type": t["trigger_type"], "order": t.get("order", 0)}
        if ids:
            spec_t["id"] = t["id"]
        block = t.get("trigger_webhook")
        if block is not None:
            block = {k: v for k, v in block.items() if k not in unspec}
            if auth and block["headers"]:
                block["headers"] = [
                    {k: v for k, v in h.items() if k != "html_value"}
                    for h in block["headers"]
                ]
            spec_t["trigger_webhook"] = block
        triggers.append(spec_t)
    stop = raw["steps"][0]
    return {
        "api_name": raw["api_name"],
        "name": raw["name"],
        "type": "global",
        "triggers": triggers,
        "steps": [
            {
                "key": "stop",
                "id": stop["id"],
                "step_type": "stop_execution",
                "order": 0,
                "parent_key": None,
                "description": stop["description"],
                "action_on_failure": stop["action_on_failure"],
                "action_stop_execution": stop["action_stop_execution"],
            }
        ],
    }


@pytest.fixture
def stop_live(webhook_live, monkeypatch):
    """`webhook_live`, served as edited: a test sets the live stop's block."""
    import kizen_builder.tools.planners.automations as ma

    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": webhook_live})
    return webhook_live


def _stop_spec(raw: dict, live_block: dict, spec_block: dict | None) -> dict:
    """`_webhook_spec` with the live stop set to ``live_block`` and the spec's
    stop block set to ``spec_block`` (None leaves it out). The step-level
    keys match live, so `keeps_live` names the stop only for its block."""
    raw["steps"][0]["action_stop_execution"] = live_block
    spec = _webhook_spec(raw, auth=True)
    spec["steps"][0].update(_live_step_keys(raw["steps"][0]))
    if spec_block is None:
        del spec["steps"][0]["action_stop_execution"]
    else:
        spec["steps"][0]["action_stop_execution"] = spec_block
    return spec


_FAIL_NOTIFY = {"action": "stop_and_fail", "notify": True}


@pytest.mark.parametrize(
    "live_block, spec_block, sent, kept",
    [
        (_FAIL_NOTIFY, None, _FAIL_NOTIFY, True),
        (_FAIL_NOTIFY, {}, _FAIL_NOTIFY, True),
        (_FAIL_NOTIFY, {"notify": False}, {**_FAIL_NOTIFY, "notify": False}, True),
        (_FAIL_NOTIFY, {"action": "pause"}, {**_FAIL_NOTIFY, "action": "pause"}, True),
        (
            _FAIL_NOTIFY,
            {"action": "pause", "notify": False},
            {"action": "pause", "notify": False},
            False,
        ),
        (
            {"action": None, "notify": False},
            None,
            {"action": "stop_and_complete", "notify": False},
            False,
        ),
        (
            {"action": None, "notify": True},
            None,
            {"action": "stop_and_complete", "notify": True},
            True,
        ),
        (
            {"action": "stop_and_complete", "notify": False},
            None,
            {"action": "stop_and_complete", "notify": False},
            False,
        ),
    ],
)
def test_update_stop_keeps_the_live_action_and_notify_it_leaves_out(
    stop_live, live_block, spec_block, sent, kept
):
    """Kizen keeps the live block on a `{}` PUT (confirmed live 2026-10-30);
    what it does with half a block is unprobed, so both keys are sent."""
    spec = _stop_spec(stop_live, live_block, spec_block)
    (op,) = plan_update_automation(spec).operations
    assert op.payload["steps"][0]["action_stop_execution"] == sent
    assert ("stop" in op.preview.get("keeps_live", [])) is kept


def test_update_new_stop_keeps_nothing_live(stop_live):
    spec = _stop_spec(stop_live, _FAIL_NOTIFY, None)
    del spec["steps"][0]["id"]
    (op,) = plan_update_automation(spec).operations
    assert op.payload["steps"][0]["action_stop_execution"] == {
        "action": "stop_and_complete"
    }


@pytest.mark.parametrize(
    "live_block, lines",
    [
        (_FAIL_NOTIFY, []),
        (
            {"action": None, "notify": False},
            [("action", "<absent>", "stop_and_complete")],
        ),
    ],
)
def test_diff_stop_without_a_block_shows_only_a_real_change(
    stop_live, live_block, lines
):
    spec = _stop_spec(stop_live, live_block, None)
    diff = diff_automation(spec)["diff"]
    assert [
        (d["path"].rsplit(".", 1)[-1], d["before"], d["after"])
        for d in diff
        if ".action_stop_execution." in d["path"]
    ] == lines


_TAGS = {"name": "tags", "data_type": "string", "is_array": True}
_INIT_ID = "0d7996b0-1f5b-4a4b-85a1-4072667b654a"
_BUMP_ID = "9a27c28b-c32a-43f6-ad80-56def1ded114"


def _variable_step(step_id, step_type, order, parent, block):
    return {
        "id": step_id,
        "step_type": step_type,
        "order": order,
        "description": step_type,
        "user_description": "",
        "parent_step_id": parent,
        "parent_condition": "",
        f"action_{step_type}": block,
        "action_on_failure": "silent_continue",
        "should_skip_execution": False,
        "error_notification_severity_level": "inherit",
    }


@pytest.fixture
def array_update_live(webhook_live, monkeypatch):
    """`webhook_live` with an array init and an update of it, served as
    edited: a test sets the live update's `value_resolution`. Returns the
    raw and a spec of it with no steps."""
    import kizen_builder.tools.planners.automations as ma

    spec = {**_webhook_spec(webhook_live, auth=True), "steps": []}
    variable = {**_TAGS, "id": "262e305c-da52-47e1-99ad-4eb80d7682bf"}
    webhook_live["steps"] = [
        _variable_step(
            _INIT_ID,
            "initialize_variable",
            0,
            None,
            {
                "sources": [],
                "variable": variable,
                "array_aggregation_mode": "add_all",
                "is_required": False,
            },
        ),
        _variable_step(
            _BUMP_ID,
            "update_variable",
            1,
            _INIT_ID,
            {**_array_update_block(), "variable": variable, "is_required": False},
        ),
    ]
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": webhook_live})
    return webhook_live, spec


def _array_update_spec(
    live: tuple[dict, dict], live_value: str | None, **spec_extra
) -> dict:
    """The live automation as a spec, its live update's `value_resolution`
    set to ``live_value``; the spec's update block gets ``spec_extra``."""
    raw, spec = live
    raw["steps"][1]["action_update_variable"]["value_resolution"] = live_value
    spec = dict(spec)
    init, bump = raw["steps"]
    spec["steps"] = [
        {
            "key": "init",
            "id": init["id"],
            "step_type": "initialize_variable",
            "order": 0,
            "parent_key": None,
            "description": init["description"],
            "action_initialize_variable": {
                "sources": [],
                "variable": dict(_TAGS),
                "array_aggregation_mode": "add_all",
            },
            **_live_step_keys(init),
        },
        {
            "key": "bump",
            "id": bump["id"],
            "step_type": "update_variable",
            "order": 1,
            "parent_key": "init",
            "description": bump["description"],
            "action_update_variable": _array_update_block(**spec_extra),
            **_live_step_keys(bump),
        },
    ]
    return spec


@pytest.mark.parametrize(
    "live_value, spec_extra, sent, kept",
    [
        ("add_only", {}, "add_only", True),
        (None, {}, None, False),
        ("add_only", {"value_resolution": "overwrite"}, "overwrite", False),
    ],
    ids=["live-kept", "live-null", "spec-wins"],
)
def test_update_keeps_the_live_value_resolution_it_leaves_out(
    array_update_live, live_value, spec_extra, sent, kept
):
    """Kizen keeps the stored value on a PUT that omits it (confirmed live
    2026-11-11); sending it keeps `diff` honest."""
    spec = _array_update_spec(array_update_live, live_value, **spec_extra)
    (op,) = plan_update_automation(spec).operations
    assert op.payload["steps"][1]["action_update_variable"].get("value_resolution") == (
        sent
    )
    assert ("bump" in op.preview.get("keeps_live", [])) is kept


def test_update_new_array_update_defaults_to_add_only(array_update_live):
    spec = _array_update_spec(array_update_live, "overwrite")
    del spec["steps"][1]["id"]
    (op,) = plan_update_automation(spec).operations
    assert op.payload["steps"][1]["action_update_variable"]["value_resolution"] == (
        "add_only"
    )


def test_diff_array_update_without_value_resolution_shows_no_change(
    array_update_live,
):
    spec = _array_update_spec(array_update_live, "add_only")
    diff = diff_automation(spec)["diff"]
    assert [d for d in diff if d["path"].endswith(".value_resolution")] == []


def _webhook_blocks(payload: dict) -> dict[str, dict]:
    return {
        t["trigger_webhook"]["name"]: t["trigger_webhook"]
        for t in payload["triggers"]
        if t["type"] == "webhook"
    }


def _auth(block: dict) -> dict:
    return {k: block[k] for k in ("auth_type", "headers", "secret") if k in block}


_LIVE_HTTP_HEADER = {
    "auth_type": "http_header",
    "headers": [
        {
            "name": "token-name",
            "value": "{{ integration_secret.partner_token }} -merge field",
            "html_value": '<p><span class="kzn-merge-field" '
            'data-merge-field-fallback-label="partner token (api)" '
            'data-merge-field-relationship="integration_secret.partner_token">'
            "{{ integration_secret.partner_token }}</span> -merge field</p>",
        }
    ],
}


def test_plan_update_omitted_webhook_auth_keeps_live_auth(webhook_live):
    """Before 2026-10-27 the PUT went out without auth and Kizen reset every
    webhook to Kizen API auth, changing its URL. The live auth now rides
    along, with the read-shape secret reduced to its api_name."""
    (op,) = plan_update_automation(_webhook_spec(webhook_live)).operations
    blocks = _webhook_blocks(op.payload)
    assert _auth(blocks["webhook_auth_triggers"]) == {"auth_type": "kizen_api"}
    assert _auth(blocks["webhook_auth_triggers_1"]) == _LIVE_HTTP_HEADER
    assert _auth(blocks["webhook_auth_triggers_2"]) == {
        "auth_type": "basic_auth",
        "secret": {"api_name": "partner_basic"},
    }
    assert _auth(blocks["webhook_auth_triggers_3"]) == {"auth_type": "none"}


def test_plan_update_matches_live_webhook_by_name_without_id(webhook_live):
    (op,) = plan_update_automation(_webhook_spec(webhook_live, ids=False)).operations
    blocks = _webhook_blocks(op.payload)
    assert _auth(blocks["webhook_auth_triggers_1"]) == _LIVE_HTTP_HEADER
    assert blocks["webhook_auth_triggers_2"]["auth_type"] == "basic_auth"
    assert blocks["webhook_auth_triggers_3"]["auth_type"] == "none"


def test_plan_update_matches_renamed_webhook_by_id(webhook_live):
    """A renamed webhook that keeps its trigger id still keeps the live auth;
    no live trigger carries the new name, so only the id can match."""
    spec = _webhook_spec(webhook_live)
    for t in spec["triggers"]:
        block = t.get("trigger_webhook")
        if block:
            block["name"] = f"renamed_{block['name']}"
    (op,) = plan_update_automation(spec).operations
    blocks = _webhook_blocks(op.payload)
    assert _auth(blocks["renamed_webhook_auth_triggers_1"]) == _LIVE_HTTP_HEADER
    assert blocks["renamed_webhook_auth_triggers_2"]["auth_type"] == "basic_auth"
    assert blocks["renamed_webhook_auth_triggers_3"]["auth_type"] == "none"


def test_plan_update_explicit_webhook_auth_is_sent_as_written(webhook_live):
    spec = _webhook_spec(webhook_live)
    for t in spec["triggers"]:
        if "trigger_webhook" in t:
            t["trigger_webhook"]["auth_type"] = "kizen_api"
    (op,) = plan_update_automation(spec).operations
    for block in _webhook_blocks(op.payload).values():
        assert _auth(block) == {"auth_type": "kizen_api"}


def test_plan_update_new_webhook_trigger_copies_no_auth(webhook_live):
    spec = _webhook_spec(webhook_live)
    spec["triggers"].append(
        {
            "trigger_type": "webhook",
            "order": 5,
            "trigger_webhook": {"name": "brand_new"},
        }
    )
    (op,) = plan_update_automation(spec).operations
    assert _auth(_webhook_blocks(op.payload)["brand_new"]) == {}


@pytest.mark.parametrize("auth", [False, True], ids=["omitted", "restated"])
def test_diff_automation_shows_no_webhook_auth_lines(webhook_live, auth):
    """A spec that leaves auth out, or restates live's auth (headers without
    `html_value`, `secret` in its read shape), diffs clean on auth."""
    diff = diff_automation(_webhook_spec(webhook_live, auth=auth))["diff"]
    auth_lines = [
        d
        for d in diff
        if any(f".{k}" in d["path"] for k in ("auth_type", "headers", "secret"))
    ]
    assert auth_lines == []


_KEPT_STEP_KEYS = (
    "description",
    "user_description",
    "should_skip_execution",
    "continue_with_branch",
    "action_on_failure",
    "error_notification_severity_level",
)
_KEPT_TRIGGER_KEYS = ("description", "user_description", "should_skip_execution")


@pytest.fixture
def ui_edited_live(patch_live_lookups, monkeypatch):
    """Fixture `merged_condition_skipped` as the live automation, after a
    builder named and annotated every step and the trigger in the UI. The
    condition is skipped down its no branch; the yes-lane delay fails
    silently with warning severity."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/merged_condition_skipped.raw.json")
    raw["triggers"][0].update(
        description="Start by hand",
        user_description="Run from the record",
        should_skip_execution=True,
    )
    for s in raw["steps"]:
        s.update(
            description=f"UI {s['step_type']} {s['order']}",
            user_description=f"note {s['order']}",
        )
    raw["steps"][1]["action_on_failure"] = "silent_continue"
    listing = [*ma.list_automations(), {"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _bare_spec(raw: dict) -> dict:
    """The live automation as a spec that carries every id and none of the
    keys an update keeps."""
    spec = _merged_condition_spec()
    spec.update(api_name=raw["api_name"], name=raw["name"])
    spec["triggers"] = [
        {"trigger_type": "manual", "order": 0, "id": raw["triggers"][0]["id"]}
    ]
    live = sorted(raw["steps"], key=lambda s: s["order"])
    for step, live_step in zip(spec["steps"], live, strict=True):
        assert step["step_type"] == live_step["step_type"]
        step.pop("action_on_failure")
        step["id"] = live_step["id"]
    return spec


def _update_steps(spec: dict) -> tuple[dict, dict]:
    (op,) = plan_update_automation(spec).operations
    return {s["key"]: s for s in op.payload["steps"]}, op.payload["triggers"][0]


def test_plan_update_omitted_step_keys_keep_live(ui_edited_live):
    """Before 2026-10-30 the PUT reset each of these to Kizen's default:
    descriptions to the type name, notes cleared, the skip and failure
    handling back to their defaults."""
    spec = _bare_spec(ui_edited_live)
    (op,) = plan_update_automation(spec).operations
    live = sorted(ui_edited_live["steps"], key=lambda s: s["order"])
    for spec_step, built, live_step in zip(
        spec["steps"], op.payload["steps"], live, strict=True
    ):
        assert built["key"] == spec_step["key"]
        for k in _KEPT_STEP_KEYS:
            assert built.get(k) == live_step.get(k), (built["key"], k)
    trigger = op.payload["triggers"][0]
    for k in _KEPT_TRIGGER_KEYS:
        assert trigger[k] == ui_edited_live["triggers"][0][k], k
    assert op.preview["keeps_live"] == [
        "trigger.manual.0",
        *(s["key"] for s in spec["steps"]),
    ]


@pytest.mark.parametrize(
    "key, value",
    [
        ("description", "Wait for a reply"),
        ("user_description", ""),
        ("should_skip_execution", False),
        ("action_on_failure", "notify_continue"),
        ("error_notification_severity_level", "error"),
    ],
)
def test_plan_update_explicit_step_key_wins(ui_edited_live, key, value):
    spec = _bare_spec(ui_edited_live)
    spec["steps"][1][key] = value
    if key in _KEPT_TRIGGER_KEYS:
        spec["triggers"][0][key] = value
    steps, trigger = _update_steps(spec)
    assert steps["wait_yes"][key] == value
    if key in _KEPT_TRIGGER_KEYS:
        assert trigger[key] == value


def test_plan_update_explicit_unskip_drops_the_live_branch(ui_edited_live):
    spec = _bare_spec(ui_edited_live)
    spec["steps"][0]["should_skip_execution"] = False
    steps, _ = _update_steps(spec)
    assert steps["check"]["should_skip_execution"] is False
    assert "continue_with_branch" not in steps["check"]


def test_plan_update_carries_the_branch_with_a_carried_skip(ui_edited_live):
    """A skipped condition sent without its branch is a 400, so the live
    branch rides along with the live skip."""
    steps, _ = _update_steps(_bare_spec(ui_edited_live))
    assert steps["check"]["should_skip_execution"] is True
    assert steps["check"]["continue_with_branch"] == "no"


@pytest.mark.parametrize("unknown", [False, True], ids=["no_id", "unknown_id"])
def test_plan_update_step_without_a_live_id_keeps_nothing(ui_edited_live, unknown):
    spec = _bare_spec(ui_edited_live)
    for n, item in enumerate((spec["steps"][1], spec["triggers"][0])):
        item.pop("id")
        if unknown:
            item["id"] = f"00000000-0000-4000-8000-00000000000{n}"
    (op,) = plan_update_automation(spec).operations
    built = _build({**spec, "active": False})
    assert op.payload["steps"][1] == built["steps"][1]
    assert op.payload["triggers"][0] == built["triggers"][0]
    assert "wait_yes" not in op.preview["keeps_live"]
    assert "trigger.manual.0" not in op.preview["keeps_live"]


def test_plan_update_preview_has_no_keeps_live_when_nothing_is_kept(ui_edited_live):
    spec = _bare_spec(ui_edited_live)
    for step in spec["steps"]:
        step.pop("id")
    spec["triggers"][0].pop("id")
    (op,) = plan_update_automation(spec).operations
    assert "keeps_live" not in op.preview


def test_plan_update_keeps_live_skips_a_step_the_carry_leaves_unchanged(
    ui_edited_live,
):
    """A step whose live settings are what the builder sends anyway is kept
    but not named: the carry changed nothing in its payload."""
    wait_no = next(s for s in ui_edited_live["steps"] if s["order"] == 2)
    wait_no.update(
        description=None, user_description="", error_notification_severity_level=None
    )
    (op,) = plan_update_automation(_bare_spec(ui_edited_live)).operations
    assert "wait_no" not in op.preview["keeps_live"]
    assert "wait_yes" in op.preview["keeps_live"]


@pytest.mark.parametrize(
    "spec_value, sent", [(None, True), (False, False)], ids=["omitted", "explicit"]
)
def test_plan_update_skip_non_working_days_keeps_live(ui_edited_live, spec_value, sent):
    """Before 2026-10-30 an update from a spec without it turned a live true
    off."""
    ui_edited_live["skip_non_working_days"] = True
    spec = _bare_spec(ui_edited_live)
    if spec_value is not None:
        spec["skip_non_working_days"] = spec_value
    (op,) = plan_update_automation(spec).operations
    assert op.payload["skip_non_working_days"] is sent


_CONCURRENCY_KEYS = (
    "trigger_throttle_seconds",
    "concurrency_limit",
    "concurrent_execution_behavior",
)
_QUEUE_ONE = {
    "concurrency_limit": "only_one_active_per_record",
    "concurrent_execution_behavior": "queue",
}


@pytest.mark.parametrize(
    "keys",
    [
        {},
        {"trigger_throttle_seconds": 0},
        {"trigger_throttle_seconds": 172800},
        {"concurrency_limit": "no_limit"},
        _QUEUE_ONE,
        {**_QUEUE_ONE, "concurrent_execution_behavior": "cancel"},
    ],
)
def test_automation_def_accepts_concurrency_settings(keys):
    auto = AutomationDef.model_validate({**_merged_condition_spec(), **keys})
    assert {k: getattr(auto, k) for k in keys} == keys


@pytest.mark.parametrize(
    "keys, message",
    [
        (
            {"concurrency_limit": "only_one_active_per_record"},
            'concurrency_limit "only_one_active_per_record" needs '
            'concurrent_execution_behavior: "queue" or "cancel".',
        ),
        (
            {"concurrent_execution_behavior": "queue"},
            "concurrent_execution_behavior works only with concurrency_limit "
            '"only_one_active_per_record"; set both, or leave both out to keep '
            "the live settings.",
        ),
        (
            {
                "concurrency_limit": "no_limit",
                "concurrent_execution_behavior": "cancel",
            },
            "concurrent_execution_behavior works only with concurrency_limit "
            '"only_one_active_per_record"; set both, or leave both out to keep '
            "the live settings.",
        ),
    ],
)
def test_automation_def_refuses_a_half_concurrency_pair(keys, message):
    """Kizen 400s the limit without a behaviour, and stores a behaviour sent
    with no_limit as null (both confirmed live 2026-12-08)."""
    spec = {**_merged_condition_spec(), **keys}
    for context in (None, {"graph": False}):
        with pytest.raises(ValueError, match=re.escape(message)):
            AutomationDef.model_validate(spec, context=context)


@pytest.mark.parametrize(
    "keys", [{"trigger_throttle_seconds": -1}, {"trigger_throttle_seconds": 172801}]
)
def test_automation_def_refuses_a_throttle_out_of_range(keys):
    with pytest.raises(ValueError, match="trigger_throttle_seconds"):
        AutomationDef.model_validate({**_merged_condition_spec(), **keys})


def test_create_payload_carries_concurrency_settings(patch_live_lookups):
    spec = {**_merged_condition_spec(), **_QUEUE_ONE, "trigger_throttle_seconds": 0}
    payload = _build(spec)
    assert {k: payload[k] for k in _CONCURRENCY_KEYS} == {
        **_QUEUE_ONE,
        "trigger_throttle_seconds": 0,
    }


def test_create_payload_without_concurrency_settings_sends_none(patch_live_lookups):
    """Kizen then stores 0.5 / no_limit / null (confirmed live 2026-12-08)."""
    payload = _build(_merged_condition_spec())
    assert not set(_CONCURRENCY_KEYS) & set(payload)


def test_plan_update_omitted_concurrency_settings_keep_live(ui_edited_live):
    ui_edited_live.update(_QUEUE_ONE, trigger_throttle_seconds=7.0)
    (op,) = plan_update_automation(_bare_spec(ui_edited_live)).operations
    assert {k: op.payload[k] for k in _CONCURRENCY_KEYS} == {
        **_QUEUE_ONE,
        "trigger_throttle_seconds": 7.0,
    }


def test_plan_update_leaves_out_a_null_live_behaviour(ui_edited_live):
    """A null behaviour is never sent with only_one_active_per_record (a 400);
    under no_limit it is simply not carried."""
    ui_edited_live.update(
        concurrency_limit="no_limit", concurrent_execution_behavior=None
    )
    (op,) = plan_update_automation(_bare_spec(ui_edited_live)).operations
    assert op.payload["concurrency_limit"] == "no_limit"
    assert "concurrent_execution_behavior" not in op.payload


def test_plan_update_no_limit_drops_the_live_behaviour(ui_edited_live):
    ui_edited_live.update(_QUEUE_ONE)
    spec = {**_bare_spec(ui_edited_live), "concurrency_limit": "no_limit"}
    (op,) = plan_update_automation(spec).operations
    assert op.payload["concurrency_limit"] == "no_limit"
    assert "concurrent_execution_behavior" not in op.payload


def test_plan_update_spec_behaviour_wins_over_live(ui_edited_live):
    ui_edited_live.update(_QUEUE_ONE)
    spec = {
        **_bare_spec(ui_edited_live),
        **_QUEUE_ONE,
        "concurrent_execution_behavior": "cancel",
    }
    (op,) = plan_update_automation(spec).operations
    assert op.payload["concurrent_execution_behavior"] == "cancel"


def _concurrency_diff(spec: dict) -> list[dict]:
    diff = diff_automation(spec)["diff"]
    return [d for d in diff if d["path"] in _CONCURRENCY_KEYS]


def test_diff_setting_the_concurrency_pair_shows_two_changes(ui_edited_live):
    ui_edited_live.update(
        concurrency_limit="no_limit", concurrent_execution_behavior=None
    )
    spec = {**_bare_spec(ui_edited_live), **_QUEUE_ONE}
    assert _concurrency_diff(spec) == [
        {
            "path": "concurrency_limit",
            "before": "no_limit",
            "after": "only_one_active_per_record",
        },
        {
            "path": "concurrent_execution_behavior",
            "before": "<absent>",
            "after": "queue",
        },
    ]


def test_diff_unchanged_concurrency_settings_show_nothing(ui_edited_live):
    ui_edited_live.update(_QUEUE_ONE, trigger_throttle_seconds=0.0)
    for spec in (
        _bare_spec(ui_edited_live),
        {**_bare_spec(ui_edited_live), **_QUEUE_ONE, "trigger_throttle_seconds": 0},
    ):
        assert _concurrency_diff(spec) == []


def test_diff_no_limit_shows_the_behaviour_leaving(ui_edited_live):
    ui_edited_live.update(_QUEUE_ONE)
    spec = {**_bare_spec(ui_edited_live), "concurrency_limit": "no_limit"}
    assert _concurrency_diff(spec) == [
        {
            "path": "concurrency_limit",
            "before": "only_one_active_per_record",
            "after": "no_limit",
        },
        {
            "path": "concurrent_execution_behavior",
            "before": "queue",
            "after": "<absent>",
        },
    ]


def test_patterns_doc_one_run_per_record_plans(patch_live_lookups):
    """The fragment in "One run per record at a time" in
    `kizen docs show automation-patterns`."""
    doc = FIXTURES.parents[1] / "src/kizen_builder/docs/specs/automation-patterns.md"
    section = doc.read_text().split("## One run per record at a time", 1)[1]
    keys = json.loads(section.split("```json", 1)[1].split("```", 1)[0])
    payload = _build({**_merged_condition_spec(), **keys})
    assert {k: payload[k] for k in _CONCURRENCY_KEYS} == keys


def test_diff_automation_omitted_ui_description_is_no_change(ui_edited_live):
    diff = diff_automation(_bare_spec(ui_edited_live))["diff"]
    kept = set(_KEPT_STEP_KEYS) | set(_KEPT_TRIGGER_KEYS)
    assert [d for d in diff if d["path"].rsplit(".", 1)[-1] in kept] == []


@pytest.mark.parametrize(
    "block, message",
    [
        (
            {"auth_type": "basic_auth", "headers": [{"name": "X-A", "value": "v"}]},
            "trigger_webhook.headers only applies when auth_type is 'http_header'; "
            "Kizen drops it for any other auth type.",
        ),
        (
            {"headers": [{"name": "X-A", "value": "v"}]},
            "trigger_webhook.headers only applies when auth_type is 'http_header'; "
            "Kizen drops it for any other auth type.",
        ),
        (
            {"auth_type": "http_header", "secret": {"api_name": "s"}},
            "trigger_webhook.secret only applies when auth_type is 'basic_auth'; "
            "Kizen drops it for any other auth type.",
        ),
        (
            {"auth_header_name": "X-A", "auth_header_value": "v"},
            "trigger_webhook.auth_header_name, auth_header_value and "
            "html_auth_header_value are no longer read by Kizen. Use auth_type "
            """'http_header' with headers: [{"name": ..., "value": ...}].""",
        ),
    ],
    ids=["headers", "headers-no-auth-type", "secret", "retired-keys"],
)
def test_webhook_auth_validator_messages(block, message):
    import re

    from pydantic import ValidationError

    from kizen_builder.models.spec import TriggerWebhookConfig

    with pytest.raises(ValidationError, match=re.escape(message)):
        TriggerWebhookConfig.model_validate({"name": "hook", **block})


def test_webhook_auth_models_accept_the_read_shape():
    from kizen_builder.models.spec import TriggerWebhookConfig

    raw = load_fixture(_WEBHOOK_RAW)
    for t in raw["triggers"]:
        if "trigger_webhook" in t:
            TriggerWebhookConfig.model_validate(t["trigger_webhook"])


def test_webhook_header_html_value_matches_the_ui_byte_for_byte():
    from kizen_builder.tools.planners.automations import _webhook_auth

    live = _LIVE_HTTP_HEADER["headers"][0]
    block = {
        "auth_type": "http_header",
        "headers": [{"name": live["name"], "value": live["value"]}],
    }
    ctx = LiveContext()
    ctx._secret_descriptions = _SECRET_DESCRIPTIONS
    out = _webhook_auth(block, ctx)
    assert out["headers"][0]["html_value"] == live["html_value"]


@pytest.mark.parametrize("html_value", ["<p>kept</p>", "", None])
def test_webhook_header_html_value_is_kept_without_lookups(html_value):
    from kizen_builder.tools.planners.automations import _webhook_auth

    header = {
        "name": "X-A",
        "value": "{{ integration_secret.x }}",
        "html_value": html_value,
    }

    out = _webhook_auth(
        {"auth_type": "http_header", "headers": [header]}, _NoLookupContext()
    )
    assert out["headers"] == [header]


@pytest.mark.parametrize(
    ("html_value", "sent"),
    [
        (_LIVE_HTTP_HEADER["headers"][0]["html_value"], None),
        ("<p>stale</p>", None),
        ("", None),
        ("<p>  {{ integration_secret.partner_token }}\n -merge field</p>", "kept"),
    ],
    ids=["current", "stale", "empty", "matching"],
)
def test_webhook_header_html_value_follows_its_value(
    patch_live_lookups, html_value, sent
):
    """With live lookups, a header's `html_value` follows `value` as a step
    text's HTML does: kept while the text matches, else re-rendered."""
    from kizen_builder.tools.planners.automations import _webhook_auth

    live = _LIVE_HTTP_HEADER["headers"][0]
    ctx = LiveContext()
    ctx._secret_descriptions = _SECRET_DESCRIPTIONS
    header = {"name": live["name"], "value": live["value"], "html_value": html_value}
    out = _webhook_auth({"auth_type": "http_header", "headers": [header]}, ctx)
    expected = html_value if sent == "kept" else live["html_value"]
    assert out["headers"][0]["html_value"] == expected


def test_webhook_header_namespace_that_is_no_object_keeps_its_fallback_label(
    patch_live_lookups,
):
    """Header tokens looked up only an integration secret before 2026-11-25.
    One whose namespace is no object, on a plan or in translate (no lookups),
    still gets the title-cased fallback label instead of failing."""
    from kizen_builder.tools.planners.automations import _webhook_auth

    header = {"name": "X-A", "value": "{{ nope.token }}"}
    expected = (
        '<p><span class="kzn-merge-field" '
        'data-merge-field-fallback-label="Token" '
        'data-merge-field-relationship="nope.token">{{ nope.token }}</span></p>'
    )
    for ctx in (LiveContext(), _NoLookupContext()):
        out = _webhook_auth({"auth_type": "http_header", "headers": [header]}, ctx)
        assert out["headers"][0]["html_value"] == expected


def test_live_to_payload_reduces_webhook_auth_without_lookups():
    """The read path (`translate`, and every `steps`/`activate`/`move` PUT)
    runs under a context that raises on any lookup; live headers always carry
    `html_value`, so nothing is derived."""
    from kizen_builder.translate import live_to_payload

    blocks = _webhook_blocks(live_to_payload(load_fixture(_WEBHOOK_RAW)))
    assert _auth(blocks["webhook_auth_triggers_1"]) == _LIVE_HTTP_HEADER
    assert blocks["webhook_auth_triggers_2"]["secret"] == {"api_name": "partner_basic"}
    assert "headers" not in blocks["webhook_auth_triggers_2"]
    assert "secret" not in blocks["webhook_auth_triggers_3"]


def test_live_to_payload_drops_retired_webhook_auth_keys():
    from kizen_builder.translate import live_to_payload

    payload = live_to_payload(
        load_fixture("automations/condition_variable_rhs_pipeline.raw.json")
    )
    for block in _webhook_blocks(payload).values():
        assert not [k for k in block if k.startswith(("auth_header", "html_auth"))]


def test_integration_secret_description_is_fetched_once(env_config):
    import respx

    from kizen_builder.tools.planners.automations import LiveContext

    with respx.mock(base_url=env_config.base_url) as router:
        route = router.get("/api/integration-secrets").respond(
            json={
                "results": [
                    {
                        "api_name": "partner_token",
                        "description": "partner token (api)",
                        "obfuscated_value": "****",
                    }
                ],
                "next": None,
            }
        )
        ctx = LiveContext()
        assert (
            ctx.integration_secret_description("partner_token") == "partner token (api)"
        )
        assert ctx.integration_secret_description("missing") is None
    assert route.call_count == 1
    assert "****" not in repr(vars(ctx))


# ---------------------------------------------------------------------------
# `active`: preserve-on-omission (the regression the reporter hit)
# ---------------------------------------------------------------------------


def test_plan_update_omitted_active_preserves_live_active(patch_live_lookups):
    """An update spec that says nothing about `active` must not deactivate a
    running automation. `form_submission` is live `active: true`; the spec
    below omits the key entirely — this is the exact shape the reporter
    hit without realising it (First-Use Feedback §7/§9 row #12)."""
    spec = {
        "api_name": "form_submission",
        "name": "Form Submission",
        "type": "global",
        "steps": [],
    }
    plan = plan_update_automation(spec)
    (op,) = plan.operations
    assert op.payload["active"] is True
    # no live state was disturbed, so the preview shows a plain value
    assert op.preview["active"] is True


def test_plan_update_explicit_false_deactivates_and_preview_names_transition(
    patch_live_lookups,
):
    """A spec that explicitly asks to turn a live-active automation off is a
    legitimate request and still does it — but the preview must name it as a
    transition, not a bare value, so `--dry-run` output is legible."""
    spec = {
        "api_name": "form_submission",
        "name": "Form Submission",
        "type": "global",
        "active": False,
        "steps": [],
    }
    plan = plan_update_automation(spec)
    (op,) = plan.operations
    assert op.payload["active"] is False
    assert op.preview["active"] == "True → False (DEACTIVATES a live automation)"


def test_plan_update_explicit_true_activates_and_preview_names_transition(
    patch_live_lookups,
):
    """The mirror case: explicitly activating a live-inactive automation is
    likewise shown as a transition. `test_two_code_steps` is live
    `active: false`."""
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "active": True,
        "steps": [],
    }
    plan = plan_update_automation(spec)
    (op,) = plan.operations
    assert op.payload["active"] is True
    assert op.preview["active"] == "False → True (ACTIVATES an inactive automation)"


def test_plan_update_active_matches_live_shows_plain_value(patch_live_lookups):
    """When the resolved `active` equals the live value, the preview must not
    raise a false alarm — a plain bool, not a transition string."""
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "active": False,
        "steps": [],
    }
    plan = plan_update_automation(spec)
    (op,) = plan.operations
    assert op.preview["active"] is False


def test_plan_create_omitted_active_defaults_false(patch_live_lookups):
    """A create spec has no live state to preserve — an omitted `active`
    keeps today's documented default of False."""
    spec = {
        "api_name": "brand_new_automation",
        "name": "Brand New Automation",
        "type": "global",
        "steps": [],
    }
    plan = plan_create_automation(spec)
    (op,) = plan.operations
    assert op.payload["active"] is False
    assert op.preview["active"] is False


HYPHENATED = "example-pipeline_project"


@pytest.fixture
def hyphenated_object(patch_live_lookups, monkeypatch):
    """An object built in the UI whose api_name has a hyphen."""
    import kizen_builder.tools.planners.automations as ma

    obj = patch_live_lookups("tax_lot")
    obj["api_name"] = HYPHENATED
    monkeypatch.setattr(
        ma,
        "get_object",
        lambda api_name: (
            obj if api_name == HYPHENATED else patch_live_lookups(api_name)
        ),
    )
    return obj


def test_plan_create_resolves_a_hyphenated_target_object(hyphenated_object):
    spec = {
        "api_name": "on_new_project",
        "name": "On New Project",
        "type": "record_based",
        "target_object": HYPHENATED,
        "triggers": [
            {
                "trigger_type": "new_entity_created",
                "order": 0,
                "trigger_new_entity_created": {},
            }
        ],
        "steps": [],
    }
    (op,) = plan_create_automation(spec).operations
    assert op.payload["custom_object_id"] == hyphenated_object["id"]


def test_steps_add_builds_its_automation_for_a_hyphenated_live_target():
    from kizen_builder.tools.automations import _payload_auto

    payload = {"name": "A", "api_name": "a", "type": "record_based", "steps": []}
    assert _payload_auto(payload, HYPHENATED).target_object == HYPHENATED


def test_create_related_entity_target_object_alias_takes_a_hyphenated_object():
    from kizen_builder.models.spec import ActionCreateRelatedEntityConfig

    block = ActionCreateRelatedEntityConfig.model_validate(
        {"target_object": HYPHENATED}
    )
    assert block.target_object == HYPHENATED


# ---------------------------------------------------------------------------
# diff_automation: live vs. spec-as-applied, no write
# ---------------------------------------------------------------------------


def test_diff_automation_rejects_unknown_api_name(patch_live_lookups):
    """Same lookup, same error text as `plan_update_automation` — reusing
    that check rather than inventing a new error message."""
    spec = {"api_name": "no_such_auto", "name": "Nope", "type": "global", "steps": []}
    with pytest.raises(PlanError, match="no automation with api_name"):
        diff_automation(spec)


def test_diff_automation_reproduced_spec_is_empty(patch_live_lookups):
    """The golden case: a spec that reproduces `test_two_code_steps`'s live
    shape — hand-authored keys, real ids echoed back, `active` omitted —
    diffs to nothing, even though the fixture's live steps use
    `live_to_payload`-synthesized keys and this spec uses different ones."""
    raw = load_fixture("automations/two_code_steps.raw.json")
    steps = sorted(raw["steps"], key=lambda s: s["order"])
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        # `active` deliberately omitted — resolves to live's `false` via
        # BCLI-016, so this also proves that resolution reaches `diff`.
        "triggers": [
            {
                "trigger_type": "manual",
                "order": 0,
                "id": raw["triggers"][0]["id"],
                "description": raw["triggers"][0]["description"],
            }
        ],
        "steps": [
            {
                "key": "step0",
                "id": steps[0]["id"],
                "step_type": "code_step",
                "order": 0,
                "parent_key": None,
                "description": steps[0]["description"],
                "user_description": steps[0]["user_description"],
                "action_on_failure": "notify_pause",
                "action_code_step": steps[0]["action_code_step"],
            },
            {
                "key": "step1",
                "id": steps[1]["id"],
                "step_type": "code_step",
                "order": 1,
                "parent_key": "step0",
                "description": steps[1]["description"],
                "user_description": steps[1]["user_description"],
                "action_on_failure": "notify_pause",
                "action_code_step": steps[1]["action_code_step"],
            },
        ],
    }
    result = diff_automation(spec)
    assert result["api_name"] == "test_two_code_steps"
    assert result["revision"] == raw["revision"]
    assert result["diff"] == []


def test_diff_automation_fills_left_out_orders_like_update(patch_live_lookups):
    """`diff` parses the spec the way `update --dry-run` does, so a spec
    that leaves `order` out (as step-types tells authors to) diffs instead
    of failing with "Field required"."""
    raw = load_fixture("automations/two_code_steps.raw.json")
    steps = sorted(raw["steps"], key=lambda s: s["order"])
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "triggers": [
            {
                "trigger_type": "manual",
                "id": raw["triggers"][0]["id"],
                "description": raw["triggers"][0]["description"],
            }
        ],
        "steps": [
            {
                "key": key,
                "id": live["id"],
                "step_type": "code_step",
                "parent_key": parent,
                "description": live["description"],
                "user_description": live["user_description"],
                "action_on_failure": "notify_pause",
                "action_code_step": live["action_code_step"],
            }
            for key, parent, live in (
                ("step0", None, steps[0]),
                ("step1", "step0", steps[1]),
            )
        ],
    }
    assert diff_automation(spec)["diff"] == []


def test_diff_automation_surfaces_active_flip(patch_live_lookups):
    """`active` is diffed like any other top-level field — no special-casing
    for the BCLI-016 bug beyond reusing `plan_update_automation`'s own
    resolution: an *explicit* flip in the spec still shows."""
    raw = load_fixture("automations/two_code_steps.raw.json")
    steps = sorted(raw["steps"], key=lambda s: s["order"])
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "active": True,  # live is false
        "triggers": [
            {
                "trigger_type": "manual",
                "order": 0,
                "id": raw["triggers"][0]["id"],
                "description": raw["triggers"][0]["description"],
            }
        ],
        "steps": [
            {
                "key": "step0",
                "id": steps[0]["id"],
                "step_type": "code_step",
                "order": 0,
                "parent_key": None,
                "description": steps[0]["description"],
                "user_description": steps[0]["user_description"],
                "action_on_failure": "notify_pause",
                "action_code_step": steps[0]["action_code_step"],
            },
            {
                "key": "step1",
                "id": steps[1]["id"],
                "step_type": "code_step",
                "order": 1,
                "parent_key": "step0",
                "description": steps[1]["description"],
                "user_description": steps[1]["user_description"],
                "action_on_failure": "notify_pause",
                "action_code_step": steps[1]["action_code_step"],
            },
        ],
    }
    result = diff_automation(spec)
    assert result["diff"] == [{"path": "active", "before": False, "after": True}]


def test_diff_automation_never_writes(patch_live_lookups, monkeypatch):
    """Constraint check: `diff_automation` must not go anywhere near
    `update_automation` (the PUT). Fails loudly if it ever does."""
    from kizen_builder.api import automations as auto_api

    def _boom(*args, **kwargs):
        raise AssertionError("diff_automation must never call update_automation")

    monkeypatch.setattr(auto_api, "update_automation", _boom)
    spec = {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "steps": [],
    }
    diff_automation(spec)  # steps=[] means every live step reports as removed


# ---------------------------------------------------------------------------
# condition filter_config: JSON spec rendering + raw normalization
# ---------------------------------------------------------------------------


@pytest.fixture
def patients_filter_schema():
    """Serve filtering-DSL schema lookups from the patients fixture."""
    from kizen_builder import filtering

    obj = load_fixture("objects/patients.json")

    class _Schema:
        def custom_object(self, api_name):
            return {"id": obj["id"], "name": api_name}

        def get_field(self, obj_id, name):
            for f in obj["fields"]:
                if name in (f["api_name"], f["id"]):
                    return {
                        "name": f["api_name"],
                        "id": f["id"],
                        "field_type": f["field_type"],
                        "is_default": False,
                        "options": f["options"] or [],
                    }
            return None

    filtering.set_default_client(_Schema())
    yield
    filtering.set_default_client(None)


def _condition_spec(filter_config, target_object="patients"):
    spec = {
        "api_name": "cond_fc_test",
        "name": "Cond FC Test",
        "type": "record_based" if target_object else "global",
        "steps": [
            {
                "key": "check",
                "step_type": "condition",
                "order": 0,
                "parent_key": None,
                "step_condition": {
                    "type": "custom_filter",
                    "filter_config": filter_config,
                },
            }
        ],
    }
    if target_object:
        spec["target_object"] = target_object
    return spec


def test_condition_filter_spec_rendered_via_dsl(
    patch_live_lookups, patients_filter_schema
):
    patients = load_fixture("objects/patients.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    payload = _build(
        _condition_spec({"all": [{"field": "mrn", "op": "=", "value": "A-1"}]})
    )
    fc = payload["steps"][0]["step_condition"]["filter_config"]
    assert fc["invalid"] is False
    assert fc["query"][0]["id"] == "query-0"
    (clause,) = fc["query"][0]["filters"]
    assert clause["field"] == f'"custom"::{mrn["id"]}'
    assert clause["value"] == "A-1"


@pytest.mark.parametrize(
    "filter_config",
    [
        {"all": [{"field": "mrn", "op": "=", "value": "A-1"}]},
        {
            "all": [
                {"record_variable": "patient", "field": "mrn", "op": "is_blank"},
                {"any": [{"field": "mrn", "op": "=", "value": "A-1"}]},
            ]
        },
    ],
)
def test_condition_filter_spec_requires_target_object(
    patch_live_lookups, patients_filter_schema, filter_config
):
    with pytest.raises(PlanError) as e:
        _build(_condition_spec(filter_config, target_object=None))
    assert str(e.value) == (
        "step 'check': filter_config clause "
        '{"field": "mrn", "op": "=", "value": "A-1"} tests a field of the '
        "automation's record, and a global automation has none. On a global "
        'automation a condition can test a variable ("variable_value") or a '
        'record variable\'s field ("record_variable" with "field"); see kizen '
        "docs show filters."
    )


def test_condition_raw_filter_config_normalized(patch_live_lookups):
    raw = {
        "and": False,
        "query": [
            {
                "and": True,
                "filters": [
                    {
                        "type": "fields",
                        "field": "name",
                        "subtype": "non_custom",
                        "condition": "=",
                        "value": "x",
                    },
                ],
            }
        ],
    }
    payload = _build(_condition_spec(raw))
    fc = payload["steps"][0]["step_condition"]["filter_config"]
    assert fc["query"][0]["id"] == "query-0"
    assert fc["invalid"] is False


def test_condition_filter_spec_compiles_a_stage_time_op(patch_live_lookups):
    """The pipeline stage ops compile through the same spec path; the stub
    object carries a stage field."""
    from kizen_builder import filtering
    from tests.filter_stub import StubClient

    filtering.set_default_client(StubClient())
    try:
        payload = _build(
            _condition_spec(
                {
                    "all": [
                        {
                            "field": "stage",
                            "op": "entered_stage",
                            "value": "Stage 1",
                            "later_than": "2026-10-01",
                        }
                    ]
                }
            )
        )
    finally:
        filtering.set_default_client(None)
    (clause,) = payload["steps"][0]["step_condition"]["filter_config"]["query"][0][
        "filters"
    ]
    assert clause["condition"] == "entered_stage"
    assert clause["value"] == "a82570ce-c4e4-4548-bbb7-8b77f94bbb9a"
    assert clause["comparison_condition"] == ">"
    assert clause["comparison_value"] == "2026-10-01"


def test_condition_filter_spec_stage_op_error_is_a_plan_error(patch_live_lookups):
    from kizen_builder import filtering
    from tests.filter_stub import StubClient

    filtering.set_default_client(StubClient())
    try:
        with pytest.raises(PlanError) as e:
            _build(
                _condition_spec(
                    {
                        "all": [
                            {
                                "field": "stage",
                                "op": "time_in_stage",
                                "value": "Stage 1",
                                "more_than": 1,
                                "units": "months",
                            }
                        ]
                    }
                )
            )
    finally:
        filtering.set_default_client(None)
    assert 'invalid filter spec: op "time_in_stage": units must be one of' in str(
        e.value
    )


def test_condition_raw_filter_config_null_value_rejected(patch_live_lookups):
    raw = {"query": [{"filters": [{"condition": "is_blank", "value": None}]}]}
    with pytest.raises(PlanError, match="null"):
        _build(_condition_spec(raw))


def test_compiled_rules_leave_the_layout_to_kizen(
    patch_live_lookups, patients_filter_schema
):
    mrn_is = {"all": [{"field": "mrn", "op": "=", "value": "A-1"}]}
    condition = _build(_condition_spec(mrn_is))["steps"][0]["step_condition"]
    search = _build(
        _search_records_spec(
            {
                "custom_object": "patients",
                "filter_type": "custom_filter",
                "filter_config": mrn_is,
                "destination_variable": "found",
            }
        )
    )["steps"][0]["action_search_records"]
    for block in (condition, search):
        (clause,) = block["filter_config"]["query"][0]["filters"]
        assert "view_model" not in clause


_RELATIVE_DATE_RULES = {
    "all": [
        {"field": "date_of_birth", "op": "within_past", "days": 7},
        {"field": "date_of_birth", "op": "within_future", "days": 3},
        {"field": "created", "op": "not_within_past", "hours": 12},
        {"field": "created", "op": "not_within_future", "days": 1},
    ]
}


def _relative(unit, offset, direction):
    return {"unit": unit, "anchor": "now", "offset": offset, "direction": direction}


def test_relative_date_rules_compile_in_condition_and_search_steps(
    patch_live_lookups, patients_filter_schema
):
    fields = _fields("patients")
    condition = _build(_condition_spec(_RELATIVE_DATE_RULES))["steps"][0]
    rules = condition["step_condition"]["filter_config"]["query"][0]["filters"]
    assert [
        (r["field"], r["condition"], r["value"], "view_model" in r) for r in rules
    ] == [
        (
            f'"custom"::{fields["date_of_birth"]}',
            "between",
            _relative("days", "7", "past"),
            False,
        ),
        (
            f'"custom"::{fields["date_of_birth"]}',
            "between",
            _relative("days", "3", "future"),
            False,
        ),
        (
            f'"custom"::{fields["created"]}',
            "!between",
            _relative("hours", "12", "past"),
            False,
        ),
        (
            f'"custom"::{fields["created"]}',
            "!between",
            _relative("days", "1", "future"),
            False,
        ),
    ]

    within_future = {
        "all": [{"field": "date_of_birth", "op": "within_future", "days": 30}]
    }
    search = _build(
        _search_records_spec(
            {
                "custom_object": "patients",
                "filter_type": "custom_filter",
                "filter_config": within_future,
                "destination_variable": "found",
            }
        )
    )["steps"][0]["action_search_records"]
    (clause,) = search["filter_config"]["query"][0]["filters"]
    assert (clause["condition"], clause["value"]) == (
        "between",
        _relative("days", "30", "future"),
    )
    assert "view_model" not in clause

    within_past_hours = {"all": [{"field": "created", "op": "within_past", "hours": 2}]}
    block = _fsr(
        _fsr_spec(
            {
                "filter_type": "custom_filter",
                "filter_config": within_past_hours,
                "destination": {"type": "automation_variable", "variable": "found"},
            },
            variable=("found", "patients"),
        )
    )
    (clause,) = block["filter_config"]["query"][0]["filters"]
    assert (clause["condition"], clause["value"]) == (
        "between",
        _relative("hours", "2", "past"),
    )
    assert "view_model" not in clause


def test_relative_date_refusal_is_a_plan_error(
    patch_live_lookups, patients_filter_schema
):
    rule = {"field": "date_of_birth", "op": "within_past", "hours": 2}
    with pytest.raises(PlanError) as e:
        _build(_condition_spec({"all": [rule]}))
    assert str(e.value) == (
        "step 'check': invalid filter spec: "
        "op \"within_past\" on field 'date_of_birth' (date) takes days; hours "
        "needs a date-time field"
    )


def test_preview_has_no_warning_for_rules_without_a_layout(
    patch_live_lookups, patients_filter_schema
):
    patients = load_fixture("objects/patients.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    spec = _condition_spec(
        {
            "all": [
                {"field": "mrn", "op": "=", "value": "A-1"},
                {"field": "mrn", "op": "starts_with", "value": "A"},
            ]
        }
    )
    raw_rule = {
        "type": "fields_v2",
        "subtype": "custom",
        "field": f'"custom"::{mrn["id"]}',
        "condition": "=",
        "value": "A-1",
    }
    spec["steps"].append(
        {
            "key": "find",
            "step_type": "search_records",
            "order": 1,
            "parent_key": "check",
            "parent_branch": "yes",
            "action_search_records": {
                "custom_object": "patients",
                "filter_type": "custom_filter",
                "filter_config": {"query": [{"filters": [raw_rule]}]},
                "destination_variable": "found",
            },
        }
    )
    spec["steps"][0].update(parent_key="init", order=1)
    spec["steps"][1]["order"] = 2
    spec["steps"].insert(
        0,
        {
            "key": "init",
            "step_type": "initialize_variable",
            "order": 0,
            "action_initialize_variable": {
                "sources": [],
                "array_aggregation_mode": "add_all",
                "variable": {
                    "name": "found",
                    "data_type": "entity",
                    "data_subtype": patients["id"],
                    "is_array": True,
                },
            },
        },
    )
    assert "warnings" not in plan_create_automation(spec).operations[0].preview


@pytest.mark.parametrize("rhs_value", [True, False], ids=["unchanged", "changed"])
def test_update_keeps_the_ui_description_and_layout_of_an_unchanged_rule(
    patch_live_lookups, rhs_value
):
    """A spec doesn't write a rule's card text or editor layout. `update`
    keeps the live ones while the rule is as it was live, and `diff` agrees
    with what it sends."""
    raw = load_fixture("automations/form_submission.raw.json")
    live = next(s for s in raw["steps"] if s["step_type"] == "condition")
    (live_rule,) = live["step_condition"]["filter_config"]["query"][0]["filters"]
    rule = {
        k: v for k, v in live_rule.items() if k not in ("description", "view_model")
    }
    spec = {
        "api_name": "form_submission",
        "name": "Form Submission",
        "type": "global",
        "steps": [
            {
                "key": "check",
                "id": live["id"],
                "step_type": "condition",
                "order": 0,
                "parent_key": None,
                "step_condition": {
                    "type": "custom_filter",
                    "filter_config": {
                        "query": [{"filters": [{**rule, "rhs_value": rhs_value}]}]
                    },
                },
            }
        ],
    }
    (op,) = plan_update_automation(spec).operations
    (sent,) = op.payload["steps"][0]["step_condition"]["filter_config"]["query"][0][
        "filters"
    ]
    dropped = [
        d
        for d in diff_automation(spec)["diff"]
        if d["path"].endswith((".filters[0].description", ".filters[0].view_model"))
    ]
    if rhs_value is True:
        assert sent["description"] == live_rule["description"]
        assert json.dumps(sent["view_model"]) == json.dumps(live_rule["view_model"])
        assert dropped == []
    else:
        assert "description" not in sent
        assert "view_model" not in sent
        assert [d["after"] for d in dropped] == ["<absent>", "<absent>"]


def _variable_spec(rule, *declarations):
    """A condition step comparing to a variable, after root-chain steps that
    declare variables."""
    spec = _condition_spec({"all": [rule]})
    (check,) = spec["steps"]
    steps = [
        {
            "key": f"declare{i}",
            "order": i,
            "parent_key": f"declare{i - 1}" if i else None,
        }
        | step
        for i, step in enumerate(declarations)
    ]
    check.update(order=len(steps), parent_key=steps[-1]["key"] if steps else None)
    spec["steps"] = [*steps, check]
    return spec


def _init_variable(name, data_type, is_array=True):
    return {
        "step_type": "initialize_variable",
        "action_initialize_variable": {
            "sources": [],
            "variable": {"name": name, "data_type": data_type, "is_array": is_array},
        },
    }


def _search_into(name, obj="patients", filter_config=None):
    return {
        "step_type": "search_records",
        "action_search_records": {
            "custom_object": {"name": obj},
            "filter_type": "custom_filter",
            "filter_config": filter_config or NAME_IS_X,
            "destination_variable": name,
        },
    }


def test_condition_compares_a_field_to_a_declared_array_variable(
    patch_live_lookups, patients_filter_schema
):
    payload = _build(
        _variable_spec(
            {"field": "gender", "op": "is_any_of", "variable": "genders"},
            _init_variable("genders", "string"),
        )
    )
    (clause,) = payload["steps"][-1]["step_condition"]["filter_config"]["query"][0][
        "filters"
    ]
    assert clause["value"] == "genders"
    assert clause["value_type"] == "variable"
    assert clause["condition"] == "is_any_of"
    assert "view_model" not in clause


@pytest.mark.parametrize(
    ("declarations", "message"),
    [
        (
            [],
            "step 'check': variable 'genders' isn't declared in this "
            "automation (declared arrays: none)",
        ),
        (
            [_init_variable("genders", "string", is_array=False)],
            "step 'check': variable 'genders' isn't an array — comparing a "
            "field to a variable needs an array variable",
        ),
        (
            # Declared by the search, so the error is about its kind.
            [_init_variable("other", "string"), _search_into("genders")],
            "step 'check': field 'gender' (dropdown) can't be compared to "
            "an entity (patients) array variable",
        ),
    ],
)
def test_condition_variable_checked_against_the_spec_declarations(
    patch_live_lookups, patients_filter_schema, declarations, message
):
    spec = _variable_spec(
        {"field": "gender", "op": "is_any_of", "variable": "genders"}, *declarations
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == message


@pytest.mark.parametrize("target_object", ["patients", None])
def test_search_records_by_object_uuid_compiles_a_field_filter(
    patch_live_lookups, patients_filter_schema, target_object
):
    patients = load_fixture("objects/patients.json")
    search = _search_into(
        "found", filter_config={"all": [{"field": "mrn", "op": "=", "value": "A-1"}]}
    )
    search["action_search_records"]["custom_object"] = patients["id"]
    spec = _variable_spec({"field": "gender", "op": "is_blank"}, search)
    if target_object is None:
        spec["steps"].pop()
        _global(spec)
    block = _build(spec)["steps"][0]["action_search_records"]
    (clause,) = block["filter_config"]["query"][0]["filters"]
    assert clause["field"] == f'"custom"::{_fields("patients")["mrn"]}'


def test_search_records_filter_compares_to_a_declared_string_variable(
    patch_live_lookups, patients_filter_schema
):
    rule = {"field": "name", "op": "=", "variable": "wanted"}
    spec = _variable_spec(
        {"field": "gender", "op": "is_blank"},
        _init_variable("wanted", "string", is_array=False),
        _search_into("found", filter_config={"all": [rule]}),
    )
    search = _build(spec)["steps"][1]["action_search_records"]
    (clause,) = search["filter_config"]["query"][0]["filters"]
    assert (clause["condition"], clause["value"], clause["value_type"]) == (
        "=",
        "wanted",
        "variable",
    )
    assert "view_model" not in clause


def _record_variable(name, obj="patients"):
    step = _init_variable(name, "entity", is_array=False)
    step["action_initialize_variable"]["variable"]["data_subtype"] = obj
    return step


def test_condition_compares_to_a_record_variable_field(
    patch_live_lookups, patients_filter_schema
):
    spec = _variable_spec(
        {
            "variable_value": "wanted",
            "op": "=",
            "record_variable_field": "patient.email_address",
        },
        _init_variable("wanted", "string", is_array=False),
        _record_variable("patient"),
    )
    fc = spec["steps"][-1]["step_condition"]["filter_config"]
    fc["all"].append(
        {"field": "mrn", "op": "!=", "record_variable_field": "patient.mrn"}
    )
    payload = _build(spec)
    by_variable, by_field = payload["steps"][-1]["step_condition"]["filter_config"][
        "query"
    ][0]["filters"]
    assert by_variable["lhs_variable_name"] == "wanted"
    assert by_variable["rhs_value"] == "patient"
    assert dict(by_variable["view_model"])["condition"] == "equals"
    assert (by_field["value"], by_field["value_type"]) == (
        "patient",
        "entity_variable_field",
    )
    assert "view_model" not in by_field
    assert _unlaid_rule_warnings(payload) == []


def test_record_variable_field_checked_against_the_spec_declarations(
    patch_live_lookups, patients_filter_schema
):
    spec = _variable_spec(
        {"field": "mrn", "op": "=", "record_variable_field": "patient.mrn"},
        _init_variable("patient", "string", is_array=False),
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == (
        "step 'check': variable 'patient' doesn't hold one record, so it has no "
        "fields to compare"
    )


def test_a_raw_record_variable_field_rule_without_a_layout_warns(
    patch_live_lookups,
):
    rule = {
        "type": "variable",
        "subtype": "automation_variable",
        "lhs_variable_name": "wanted",
        "condition": "=",
        "rhs_value": "patient",
        "rhs_value_type": "entity_variable_field",
        "value_type": "entity_variable_field",
        "entity_variable_field": "<field uuid>",
    }
    spec = _condition_spec({"query": [{"filters": [rule, {**rule, "view_model": []}]}]})
    assert _unlaid_rule_warnings(_build(spec)) == [
        "step 'check': the rule on variable 'wanted' compares to a record "
        "variable field and has no view_model. Kizen writes no layout for it, so "
        "the editor shows nothing of the step. It still runs."
    ]


def test_condition_tests_a_record_variable_field(
    patch_live_lookups, patients_filter_schema
):
    spec = _variable_spec(
        {"record_variable": "patient", "field": "mrn", "op": "=", "value": "x"},
        _record_variable("patient"),
    )
    payload = _build(spec)
    (rule,) = payload["steps"][-1]["step_condition"]["filter_config"]["query"][0][
        "filters"
    ]
    assert rule == {
        "type": "variable",
        "subtype": "entity_variable_field",
        "entity_variable_name": "patient",
        "field": "mrn",
        "condition": "=",
        "value": "x",
    }
    assert _unlaid_rule_warnings(payload) == []


def test_record_variable_refusal_names_the_step(
    patch_live_lookups, patients_filter_schema
):
    spec = _variable_spec(
        {"record_variable": "patient", "field": "mrn", "op": "=", "value": "x"},
        _init_variable("patient", "entity", is_array=True),
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == (
        "step 'check': variable 'patient' doesn't hold one record, so it has no "
        "fields to compare"
    )


def test_a_raw_record_variable_rule_vs_another_without_a_layout_warns(
    patch_live_lookups,
):
    rule = {
        "type": "variable",
        "subtype": "entity_variable_field",
        "entity_variable_name": "rec_var",
        "field": "score",
        "condition": "<",
        "value": "rec_b",
        "value_type": "entity_variable_field",
        "entity_variable_field": "<field uuid>",
    }
    static = {k: v for k, v in rule.items() if k != "value_type"}
    spec = _condition_spec(
        {"query": [{"filters": [rule, {**rule, "view_model": []}, static]}]}
    )
    assert _unlaid_rule_warnings(_build(spec)) == [
        "step 'check': the rule on record variable 'rec_var' compares to another "
        "record variable's field without the Kizen editor's layout. Kizen lays it "
        "out as a static value, so the editor shows it wrong. It still runs."
    ]


def test_search_records_filter_variable_checked_against_the_declarations(
    patch_live_lookups, patients_filter_schema
):
    rule = {"field": "name", "op": "=", "variable": "wanted"}
    spec = _variable_spec(
        {"field": "gender", "op": "is_blank"},
        _search_into("found", filter_config={"all": [rule]}),
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == (
        "step 'declare0': variable 'wanted' isn't declared in this automation "
        "(declared arrays: found)"
    )


# A global automation's condition step: variable and record variable rules
# compile with no object (confirmed live 2026-12-16).


def _global(spec):
    spec.pop("target_object")
    spec["type"] = "global"
    return spec


def _global_rules(filter_config, *declarations):
    spec = _global(_variable_spec({"field": "x"}, *declarations))
    spec["steps"][-1]["step_condition"]["filter_config"] = filter_config
    step = _build(spec)["steps"][-1]
    return step["step_condition"]["filter_config"]["query"]


def _global_head(filter_type):
    vars_ = [["fields_settings_search", True], ["client_tag_field_id", None]]
    return ["filter_type", {"vars": vars_, "filter_type": filter_type}]


def test_global_condition_static_variable_rule(
    patch_live_lookups, patients_filter_schema
):
    rule = {"variable_value": "source", "op": "=", "value": "linkedin"}
    (group,) = _global_rules(
        {"all": [rule]}, _init_variable("source", "string", is_array=False)
    )
    assert group["filters"] == [
        {
            "type": "variable",
            "subtype": "automation_variable",
            "lhs_variable_name": "source",
            "condition": "=",
            "rhs_value": "linkedin",
            "rhs_value_type": "static",
        }
    ]


def test_global_condition_laid_out_rules_name_no_object(
    patch_live_lookups, patients_filter_schema
):
    (group,) = _global_rules(
        {
            "all": [
                {"variable_value": "due", "op": "within_past", "days": 7},
                {
                    "variable_value": "wanted",
                    "op": "=",
                    "record_variable_field": "patient.email_address",
                },
                {
                    "record_variable": "patient",
                    "field": "date_of_birth",
                    "op": "within_past",
                    "days": 7,
                },
            ]
        },
        _init_variable("due", "date", is_array=False),
        _init_variable("wanted", "string", is_array=False),
        _record_variable("patient"),
    )
    assert [r["view_model"][0] for r in group["filters"]] == [
        _global_head("variable"),
        _global_head("variable"),
        _global_head("entity_variable_field"),
    ]


def test_global_condition_record_variable_rule_nested_in_any(
    patch_live_lookups, patients_filter_schema
):
    on_patient = {"record_variable": "patient", "field": "mrn", "op": "=", "value": "x"}
    query = _global_rules(
        {
            "all": [
                {"variable_value": "source", "op": "!=", "value": "x"},
                {"any": [on_patient, {"variable_value": "source", "op": "is_blank"}]},
            ]
        },
        _init_variable("source", "string", is_array=False),
        _record_variable("patient"),
    )
    rules = [r for g in query for r in g["filters"]]
    assert [r.get("condition") for r in rules] == ["!=", "=", "is_blank"]
    assert rules[1] == {
        "type": "variable",
        "subtype": "entity_variable_field",
        "entity_variable_name": "patient",
        "field": "mrn",
        "condition": "=",
        "value": "x",
    }
    assert not any("view_model" in r for r in rules)


_FLAG_IS_SET = {
    "all": [
        {"variable_value": "flag", "op": "=", "value": True},
        {"variable_value": "found", "op": "not_blank"},
    ]
}


@pytest.mark.parametrize("target_object", ["patients", None])
def test_boolean_and_blank_rules_in_every_filtering_step(
    patch_live_lookups, patients_filter_schema, target_object
):
    fsr = {
        "step_type": "find_single_record",
        "action_find_single_record": {
            "custom_object": "patients",
            "filter_type": "custom_filter",
            "filter_config": _FLAG_IS_SET,
            "sort_field": "mrn",
            "sort_direction": "asc",
            "destination": {"type": "automation_variable", "variable": "one"},
        },
    }
    spec = _variable_spec(
        _FLAG_IS_SET["all"][0],
        _init_variable("flag", "boolean", is_array=False),
        _record_variable("one"),
        _search_into("found", filter_config=_FLAG_IS_SET),
        fsr,
    )
    spec["steps"][-1]["step_condition"]["filter_config"] = _FLAG_IS_SET
    if target_object is None:
        _global(spec)
    steps = {s["type"]: s for s in _build(spec)["steps"]}
    expected = [
        {
            "type": "variable",
            "subtype": "automation_variable",
            "lhs_variable_name": "flag",
            "condition": "=",
            "rhs_value": True,
            "rhs_value_type": "static",
        },
        {
            "type": "variable",
            "subtype": "automation_variable",
            "lhs_variable_name": "found",
            "condition": "is_blank",
            "value": False,
        },
    ]
    for kind, block in [
        ("condition", "step_condition"),
        ("search_records", "action_search_records"),
        ("find_single_record", "action_find_single_record"),
    ]:
        fc = steps[kind][block]["filter_config"]
        assert fc["query"][0]["filters"] == expected, kind


_MERGE_FIELD_RULE = {"field": "name", "op": "=", "value": "{{ custom_objects.name }}"}


@pytest.mark.parametrize(
    "filter_config",
    [
        {"all": [_MERGE_FIELD_RULE]},
        {"any": [{"all": [{"field": "name", "op": "is_blank"}, _MERGE_FIELD_RULE]}]},
        {"all": [{**_MERGE_FIELD_RULE, "op": "is_any_of", "value": ["{{ x }}"]}]},
    ],
)
def test_search_records_refuses_a_merge_field_in_a_filter_value(
    patch_live_lookups, patients_filter_schema, filter_config
):
    spec = _variable_spec(
        {"field": "gender", "op": "is_blank"},
        _search_into("found", filter_config=filter_config),
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == (
        "step 'declare0': Kizen doesn't fill merge fields in a filter value; it "
        'stores "{{ … }}" as text and matches nothing. Copy the value into a string '
        'variable and compare with "variable": "<name>" — kizen docs show filters.'
    )


def test_condition_refuses_a_merge_field_in_a_filter_value(
    patch_live_lookups, patients_filter_schema
):
    with pytest.raises(PlanError, match="^step 'check': Kizen doesn't fill merge"):
        _build(_condition_spec({"all": [_MERGE_FIELD_RULE]}))


def test_search_records_passes_a_raw_merge_field_through(
    patch_live_lookups, patients_filter_schema
):
    raw = copy.deepcopy(NAME_IS_X)
    raw["query"][0]["filters"][0]["value"] = "{{ custom_objects.name }}"
    spec = _variable_spec(
        {"field": "gender", "op": "is_blank"},
        _search_into("found", filter_config=raw),
    )
    search = _build(spec)["steps"][0]["action_search_records"]
    assert search["filter_config"]["query"][0]["filters"][0]["value"] == (
        "{{ custom_objects.name }}"
    )


# A condition with no rules is accepted by the API, but the Kizen UI shows an
# error on the step (reported 2026-09-29), so the spec and patch paths reject it.


def _with_condition(spec, step_condition, **step_fields):
    (step,) = spec["steps"]
    step["step_condition"] = step_condition
    step.update(step_fields)
    return spec


@pytest.mark.parametrize(
    ("step_condition", "message"),
    [
        (
            {"type": "custom_filter", "filter_config": {"and": False, "query": []}},
            "'check' has no filter rules",
        ),
        (
            {"type": "custom_filter", "filter_config": {"query": [{"filters": []}]}},
            r"'check' has an empty rule group \(query\[0\]\)",
        ),
        ({}, "'check' has no filter rules"),
        ({"type": "in_group"}, r"'check' \(in_group\) has no group_ids"),
        (
            {"type": "not_in_group", "group_ids": []},
            r"'check' \(not_in_group\) has no group_ids",
        ),
    ],
    ids=["empty_query", "empty_group", "empty_block", "in_group", "not_in_group"],
)
def test_condition_without_rules_rejected(patch_live_lookups, step_condition, message):
    spec = _with_condition(_condition_spec(None), step_condition)
    with pytest.raises(PlanError, match=message):
        _build(spec)


def test_skipped_condition_without_rules_rejected(patch_live_lookups):
    spec = _with_condition(
        _condition_spec(None),
        {"type": "custom_filter", "filter_config": {"query": []}},
        should_skip_execution=True,
        continue_with_branch="yes",
    )
    with pytest.raises(PlanError, match="'check' has no filter rules"):
        _build(spec)


def test_in_group_condition_with_group_ids_builds(patch_live_lookups):
    spec = _with_condition(
        _condition_spec(None), {"type": "in_group", "group_ids": ["g-1"]}
    )
    block = _build(spec)["steps"][0]["step_condition"]
    assert block["group_ids"] == ["g-1"]


_LIVE_PAYLOAD = {
    "name": "Cond",
    "api_name": "cond",
    "type": "record_based",
    "steps": [],
}


def test_steps_add_condition_without_rules_rejected(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step

    step = {
        "key": "new_check",
        "step_type": "condition",
        "step_condition": {"type": "custom_filter", "filter_config": {"query": []}},
    }
    with pytest.raises(PlanError, match="'new_check' has no filter rules"):
        build_wire_step(step, _LIVE_PAYLOAD, "patients")


def test_steps_edit_condition_without_rules_rejected(patch_live_lookups):
    from kizen_builder.tools.automations import normalize_step_patch

    patch = {
        "step_condition": {"type": "custom_filter", "filter_config": {"query": []}}
    }
    with pytest.raises(PlanError, match="'check' has no filter rules"):
        normalize_step_patch(patch, "check", "condition", _LIVE_PAYLOAD, "patients")


_GENDERS_DECLARED = {
    **_LIVE_PAYLOAD,
    "steps": [
        {
            "key": "declare",
            "type": "initialize_variable",
            "action_initialize_variable": {
                "sources": [],
                "variable": {
                    "name": "genders",
                    "data_type": "string",
                    "is_array": True,
                },
            },
        }
    ],
}
_GENDERS_RULE = {
    "type": "custom_filter",
    "filter_config": {
        "all": [{"field": "gender", "op": "is_any_of", "variable": "genders"}]
    },
}


def _steps_add(payload):
    from kizen_builder.tools.automations import build_wire_step

    step = {"key": "check", "step_type": "condition", "step_condition": _GENDERS_RULE}
    return build_wire_step(step, payload, "patients")["step_condition"]


def _steps_edit(payload):
    from kizen_builder.tools.automations import normalize_step_patch

    patch = {"step_condition": _GENDERS_RULE}
    return normalize_step_patch(patch, "check", "condition", payload, "patients")[
        "step_condition"
    ]


@pytest.mark.parametrize("patch_step", [_steps_add, _steps_edit])
def test_steps_add_and_edit_see_the_live_variable_declarations(
    patch_live_lookups, patients_filter_schema, patch_step
):
    (clause,) = patch_step(_GENDERS_DECLARED)["filter_config"]["query"][0]["filters"]
    assert clause["value"] == "genders"
    with pytest.raises(PlanError) as e:
        patch_step(_LIVE_PAYLOAD)
    assert str(e.value) == (
        "step 'check': variable 'genders' isn't declared in this automation "
        "(declared arrays: none)"
    )


@pytest.mark.parametrize(
    "step_type, block, key",
    [
        (
            "create_related_entity",
            {"new_entity_name": "x", "new_setting": 1},
            "new_setting",
        ),
        # Exempt on a live read, but a patch that sets it would change nothing.
        (
            "modify_related_entities",
            {"automation_variables": ["v"]},
            "automation_variables",
        ),
    ],
)
def test_steps_edit_refuses_a_key_the_builder_does_not_read(step_type, block, key):
    from kizen_builder.tools.automations import normalize_step_patch

    patch = {_block_field_for(step_type): block}
    with pytest.raises(
        PlanError, match=rf"^step 'edited' \S+: {key} would be silently dropped"
    ):
        normalize_step_patch(patch, "edited", step_type, _LIVE_PAYLOAD, "patients")


def test_steps_edit_without_condition_block_not_checked(patch_live_lookups):
    """A live automation that already carries an empty condition can still be
    edited, e.g. to rename the step, without the patch tripping the check."""
    from kizen_builder.tools.automations import normalize_step_patch

    patch = {"user_description": "renamed"}
    assert (
        normalize_step_patch(patch, "check", "condition", _LIVE_PAYLOAD, "patients")
        == patch
    )


# ---------------------------------------------------------------------------
# search_records step — confirmed live (2026-07-22): custom_object/
# filter_groups/destination_variable are each {"id"|"name": ...} objects on
# write, per the public /api/docs/schema SearchRecordsRequest — NOT the bare
# scalars most other action steps in this file use for analogous fields.
# ---------------------------------------------------------------------------


def _search_records_spec(action_config, target_object=None):
    spec = {
        "api_name": "search_records_test",
        "name": "Search Records Test",
        "type": "record_based" if target_object else "global",
        "steps": [
            {
                "key": "s1",
                "step_type": "search_records",
                "order": 0,
                "parent_key": None,
                "action_search_records": action_config,
            }
        ],
    }
    if target_object:
        spec["target_object"] = target_object
    return spec


def test_step_search_records_all_records(patch_live_lookups):
    patients = load_fixture("objects/patients.json")
    payload = _build(
        _search_records_spec(
            {
                "custom_object": "patients",
                "filter_type": "all_records",
                "destination_variable": "found_patients",
                "destination_variable_resolution": "overwrite",
            }
        )
    )
    action = payload["steps"][0]["action_search_records"]
    assert action["custom_object"] == {"id": patients["id"]}
    assert action["destination_variable"] == {"name": "found_patients"}
    assert action["filter_type"] == "all_records"
    assert action["destination_variable_resolution"] == "overwrite"
    assert action["filter_config"] is None
    assert action["filter_groups"] == []


def test_step_search_records_filter_groups_by_id(patch_live_lookups):
    """filter_groups entries already carrying an id (a live read's expanded
    shape, or an author-supplied UUID) pass through without a saved-filter-
    group lookup."""
    group_id = "18fea0cc-7ecd-4085-a7ad-dc8337782abd"
    payload = _build(
        _search_records_spec(
            {
                "custom_object": "patients",
                "filter_type": "in_group",
                "filter_groups": [
                    group_id,
                    {"id": "22222222-2222-4222-8222-222222222222", "name": "Other"},
                ],
                "destination_variable": "found_patients",
            }
        )
    )
    action = payload["steps"][0]["action_search_records"]
    assert action["filter_groups"] == [
        {"id": group_id},
        {"id": "22222222-2222-4222-8222-222222222222"},
    ]


def test_step_search_records_custom_filter_uses_own_object_not_target_object(
    patch_live_lookups, patients_filter_schema
):
    """A global automation has no target_object, but search_records' own
    custom_object still resolves filter_config field names correctly."""
    patients = load_fixture("objects/patients.json")
    mrn = next(f for f in patients["fields"] if f["api_name"] == "mrn")
    payload = _build(
        _search_records_spec(
            {
                "custom_object": "patients",
                "filter_type": "custom_filter",
                "filter_config": {"all": [{"field": "mrn", "op": "=", "value": "A-1"}]},
                "destination_variable": "found_patients",
            },
            target_object=None,
        )
    )
    fc = payload["steps"][0]["action_search_records"]["filter_config"]
    (clause,) = fc["query"][0]["filters"]
    assert clause["field"] == f'"custom"::{mrn["id"]}'


def test_step_search_records_unknown_object_errors(patch_live_lookups):
    with pytest.raises(PlanError, match="not found"):
        _build(
            _search_records_spec(
                {
                    "custom_object": "no_such_object",
                    "filter_type": "all_records",
                    "destination_variable": "found_patients",
                }
            )
        )


# ---------------------------------------------------------------------------
# find_single_record step — wire shapes confirmed live 2026-11-25: sort_field
# and the destination's fields are bare UUIDs, the destination variable a
# name; custom_object and filter_groups as search_records sends them.
# ---------------------------------------------------------------------------

_FSR_GROUP = "18fea0cc-7ecd-4085-a7ad-dc8337782abd"


def _fields(api_name: str) -> dict[str, str]:
    return {
        f["api_name"]: f["id"]
        for f in load_fixture(f"objects/{api_name}.json")["fields"]
    }


def _fsr_spec(block, *, kind="record_based", variable=None):
    steps = []
    if variable:
        name, subtype = variable
        steps.append(
            {
                "key": "v",
                "step_type": "initialize_variable",
                "order": 0,
                "parent_key": None,
                "action_initialize_variable": {
                    "variable": {
                        "name": name,
                        "data_type": "entity",
                        "data_subtype": subtype,
                    },
                    "sources": [],
                },
            }
        )
    steps.append(
        {
            "key": "find",
            "step_type": "find_single_record",
            "order": len(steps),
            "parent_key": "v" if variable else None,
            "action_find_single_record": {
                "custom_object": "patients",
                "filter_type": "all_records",
                "sort_field": "mrn",
                "sort_direction": "asc",
                **block,
            },
        }
    )
    spec = {"api_name": "fsr_test", "name": "FSR Test", "type": kind, "steps": steps}
    if kind == "record_based":
        spec["target_object"] = "encounters"
    return spec


def _fsr(spec) -> dict:
    step = next(s for s in _build(spec)["steps"] if s["key"] == "find")
    return step["action_find_single_record"]


def test_find_single_record_into_a_variable_with_a_custom_filter(
    patch_live_lookups, patients_filter_schema
):
    patients = load_fixture("objects/patients.json")
    mrn = _fields("patients")["mrn"]
    block = _fsr(
        _fsr_spec(
            {
                "filter_type": "custom_filter",
                "filter_config": {"all": [{"field": "mrn", "op": "=", "value": "A-1"}]},
                "destination": {"type": "automation_variable", "variable": "found"},
            },
            variable=("found", "patients"),
        )
    )
    (clause,) = block.pop("filter_config")["query"][0]["filters"]
    assert clause["field"] == f'"custom"::{mrn}'
    assert block == {
        "custom_object": {"id": patients["id"]},
        "filter_type": "custom_filter",
        "filter_groups": [],
        "sort_field": mrn,
        "sort_direction": "asc",
        "destination": {"type": "automation_variable", "variable": "found"},
    }


def test_find_single_record_into_this_record_field_from_a_group(patch_live_lookups):
    block = _fsr(
        _fsr_spec(
            {
                "filter_type": "in_group",
                "filter_groups": [_FSR_GROUP],
                "sort_field": "patients.mrn",
                "sort_direction": "desc",
                "destination": {
                    "type": "context_entity_field",
                    "field": "encounters.patient_rel",
                },
            }
        )
    )
    assert block["filter_config"] is None
    assert block["filter_groups"] == [{"id": _FSR_GROUP}]
    assert block["sort_field"] == _fields("patients")["mrn"]
    assert block["destination"] == {
        "type": "context_entity_field",
        "field": _fields("encounters")["patient_rel"],
    }


def test_find_single_record_into_a_related_record_field(patch_live_lookups):
    block = _fsr(
        _fsr_spec(
            {
                "filter_type": "not_in_group",
                "filter_groups": [{"id": _FSR_GROUP, "name": "Mine"}],
                "destination": {
                    "type": "related_object_field",
                    "relationship_field": "encounters.patient_rel",
                    "field": "patients.encounters",
                },
            }
        )
    )
    assert block["filter_groups"] == [{"id": _FSR_GROUP}]
    assert block["destination"] == {
        "type": "related_object_field",
        "relationship_field": _fields("encounters")["patient_rel"],
        "field": _fields("patients")["encounters"],
    }


def test_find_single_record_into_a_record_variable_field(patch_live_lookups):
    sort_id = "1111c67d-f9c0-4bab-985e-b6306722dbce"
    block = _fsr(
        _fsr_spec(
            {
                "sort_field": sort_id,
                "destination": {
                    "type": "automation_entity_variable_field",
                    "variable": "found",
                    "field": "patients.encounters",
                },
            },
            kind="global",
            variable=("found", "patients"),
        )
    )
    assert block["sort_field"] == sort_id
    assert block["destination"] == {
        "type": "automation_entity_variable_field",
        "variable": "found",
        "field": _fields("patients")["encounters"],
    }


def test_find_single_record_sends_the_three_choices_only_when_set(patch_live_lookups):
    dest = {"type": "context_entity_field", "field": "encounters.patient_rel"}
    choices = {
        "when_no_records_found": "blank",
        "when_multiple_records_found": "error",
        "conflict_resolution": "update_if_blank",
    }
    unset = _fsr(_fsr_spec({"destination": dest}))
    assert not set(choices) & set(unset)
    block = _fsr(_fsr_spec({"destination": dest, **choices}))
    assert {k: block[k] for k in choices} == choices


@pytest.mark.parametrize(
    "block, variable, kind, message",
    [
        (
            {"filter_type": "custom_filter"},
            None,
            "record_based",
            "filter_type custom_filter needs filter_config; use all_records",
        ),
        (
            {"filter_type": "in_group"},
            None,
            "record_based",
            "filter_type in_group needs filter_groups",
        ),
        (
            {"filter_type": "not_in_group"},
            None,
            "record_based",
            "filter_type not_in_group needs filter_groups",
        ),
        (
            {"destination": {"type": "context_entity_field", "field": "patients.mrn"}},
            None,
            "global",
            "a global automation can write the found record only to a variable",
        ),
        (
            {"destination": {"type": "automation_variable", "variable": "nope"}},
            None,
            "record_based",
            "destination variable 'nope' must be an entity variable of patients",
        ),
        (
            {"destination": {"type": "automation_variable", "variable": "found"}},
            ("found", "encounters"),
            "record_based",
            "destination variable 'found' must be an entity variable of patients",
        ),
    ],
    ids=[
        "custom-filter",
        "in-group",
        "not-in-group",
        "global",
        "undeclared",
        "other-object",
    ],
)
def test_find_single_record_refusals(
    patch_live_lookups, block, variable, kind, message
):
    block = {
        "destination": {"type": "automation_variable", "variable": "found"},
        **block,
    }
    variable = variable or ("found", "patients")
    if "nope" in str(block):
        variable = None
    with pytest.raises(PlanError, match="find_single_record step 'find'") as e:
        _build(_fsr_spec(block, kind=kind, variable=variable))
    assert message in str(e.value)


def test_find_single_record_read_rebuilds_to_the_write_shape():
    """The UI-built capture: each block reads expanded and writes bare,
    without the read's null value keys, and re-plans to itself."""
    from kizen_builder.models.spec.automations_actions_data import (
        ActionFindSingleRecordConfig,
    )
    from kizen_builder.tools.planners.automations import _step_find_single_record
    from kizen_builder.translate import _SHIM_AUTO, _SHIM_CTX, live_to_payload

    raw = load_fixture("automations/find_single_record.raw.json")
    reads = [s for s in raw["steps"] if s["step_type"] == "find_single_record"]
    written = [
        s["action_find_single_record"]
        for s in live_to_payload(raw)["steps"]
        if s["type"] == "find_single_record"
    ]
    assert {w["destination"]["type"] for w in written} == {
        "automation_variable",
        "context_entity_field",
        "related_object_field",
        "automation_entity_variable_field",
    }
    for read, block in zip(reads, written, strict=True):
        read = read["action_find_single_record"]
        ActionFindSingleRecordConfig.model_validate(block)
        assert block["sort_field"] == read["sort_field"]["id"]
        assert block["custom_object"] == {"id": read["custom_object"]["id"]}
        assert block["filter_groups"] == [
            {"id": g["id"]} for g in read["filter_groups"]
        ]
        dest = block["destination"]
        assert not {"value", "value_custom_object", "value_datatype"} & set(dest)
        assert all(isinstance(v, str) for v in dest.values())
        assert _step_find_single_record(block, _SHIM_AUTO, _SHIM_CTX) == block


@pytest.fixture
def fsr_live(patch_live_lookups, monkeypatch):
    """The UI-built find_single_record capture as the live automation, its
    target served by the patients fixture."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/find_single_record.raw.json")
    patients = load_fixture("objects/patients.json")
    raw["custom_object"].update(id=patients["id"], name="patients")
    listing = [*ma.list_automations(), {"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _fsr_capture_spec(raw: dict) -> dict:
    spec = _capture_spec(raw)
    spec["target_object"] = "patients"
    return spec


def test_diff_of_the_unchanged_find_single_record_capture_is_empty(fsr_live):
    assert diff_automation(_fsr_capture_spec(fsr_live))["diff"] == []


def test_update_omitting_find_single_record_choices_keeps_live(fsr_live):
    """A PUT that leaves them out resets them to error/use_first/overwrite
    (confirmed live 2026-11-25)."""
    spec = _fsr_capture_spec(fsr_live)
    choices = (
        "when_no_records_found",
        "when_multiple_records_found",
        "conflict_resolution",
    )
    for step in spec["steps"]:
        if step["step_type"] == "find_single_record":
            for key in choices:
                step["action_find_single_record"].pop(key)
    payload, keeps_live = _planned(spec)
    sent = {
        s["key"]: tuple(s["action_find_single_record"].get(k) for k in choices)
        for s in payload["steps"]
        if s["type"] == "find_single_record"
    }
    assert sent == {
        "s01_find_single_record": ("blank", "error", "add_only"),
        "s02_find_single_record": ("error", "blank", "overwrite_except_null"),
        "s03_find_single_record": ("error", "use_first", "overwrite"),
        "s04_find_single_record": ("error", "use_first", "update_if_blank"),
    }
    assert "s03_find_single_record" not in keeps_live
    assert {
        "s01_find_single_record",
        "s02_find_single_record",
        "s04_find_single_record",
    } <= set(keeps_live)


# ---------------------------------------------------------------------------
# schedule_activity — association_configs (ticket 20260720-173206) and
# assigned_to (ticket 20260722-153607) write-dialect fixes.
# ---------------------------------------------------------------------------


def _schedule_activity_spec(action_config, target_object="patients"):
    return {
        "api_name": "schedule_activity_test",
        "name": "Schedule Activity Test",
        "type": "record_based",
        "target_object": target_object,
        "steps": [
            {
                "key": "s1",
                "step_type": "schedule_activity",
                "order": 0,
                "parent_key": None,
                "action_schedule_activity": action_config,
            }
        ],
    }


def test_step_schedule_activity_sends_a_plain_note_as_html(patch_live_lookups):
    """The builder stores the note as HTML in `note`; `html_note` reaches
    nothing but is passed through (confirmed live 2026-11-25)."""
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "note": "Plain note\n\nFor {{ custom_objects.mrn }}",
                "html_note": "<p><strong>Rich</strong> note</p>",
            }
        )
    )
    action = payload["steps"][0]["action_schedule_activity"]
    assert action["note"] == (
        '<p>Plain note</p><p></p><p>For <span class="kzn-merge-field" '
        'data-merge-field-fallback-label="Medical Record Number (MRN)" '
        'data-merge-field-relationship="custom_objects.mrn">'
        "{{ custom_objects.mrn }}</span></p>"
    )
    assert action["html_note"] == "<p><strong>Rich</strong> note</p>"


def test_step_schedule_activity_keeps_an_html_note_byte_for_byte(patch_live_lookups):
    raw = load_fixture("automations/activity_logged_schedule_activity.raw.json")
    (note,) = [
        s["action_schedule_activity"]["note"]
        for s in raw["steps"]
        if s["step_type"] == "schedule_activity"
    ]
    payload = _build(
        _schedule_activity_spec(
            {"activity_type_id": "11111111-1111-4111-8111-111111111111", "note": note}
        )
    )
    assert payload["steps"][0]["action_schedule_activity"]["note"] == note


def test_step_schedule_activity_resolves_field_refs_to_field_ids(patch_live_lookups):
    """`field_ref` is a spec convenience: the wire takes only `field_id`."""
    patients = load_fixture("objects/patients.json")
    by_name = {f["api_name"]: f["id"] for f in patients["fields"]}
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "schedule": {
                    "type": "on_or_around_date",
                    "on_or_around_date": {
                        "field_ref": "patients.date_of_birth",
                        "date_offset": "days_after",
                        "date_offset_days": 1,
                        "time": "09:00",
                    },
                },
                "assigned_to": {
                    "assignment_type": "team_selector_field",
                    "field_ref": "owner",
                },
            }
        )
    )
    action = payload["steps"][0]["action_schedule_activity"]
    assert action["schedule"]["on_or_around_date"] == {
        "field_id": by_name["date_of_birth"],
        "date_offset": "days_after",
        "date_offset_days": 1,
        "time": "09:00",
    }
    assert action["assigned_to"] == {
        "assignment_type": "team_selector_field",
        "field_id": by_name["owner"],
    }


@pytest.mark.parametrize(
    "schedule",
    [
        {"type": "later"},
        {"type": "with_delay"},
        {"type": "with_delay", "with_delay": {"delay_type": "days", "delay_value": 1}},
        {"type": "with_delay", "with_delay": {"delay_type": "day", "delay_value": 0}},
        {
            "type": "on_or_around_date",
            "on_or_around_date": {"date_offset": "on_day", "date_offset_days": 0},
        },
    ],
)
def test_step_schedule_activity_refuses_a_malformed_schedule(schedule):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AutomationDef.model_validate(
            _schedule_activity_spec({"activity_type": "call", "schedule": schedule})
        )


def test_step_schedule_activity_association_configs_author_shape(patch_live_lookups):
    patients = load_fixture("objects/patients.json")
    encounters_field = next(
        f for f in patients["fields"] if f["api_name"] == "encounters"
    )
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "association_configs": [
                    {
                        "object": "patients",
                        "source": "related_field",
                        "relationship_field_ref": "encounters",
                    },
                    {"object": "patients", "source": "none"},
                ],
            }
        )
    )
    configs = payload["steps"][0]["action_schedule_activity"]["association_configs"]
    assert configs[0] == {
        "custom_object_id": patients["id"],
        "association_source": "related_field",
        "relationship_field_id": encounters_field["id"],
    }
    assert configs[1] == {
        "custom_object_id": patients["id"],
        "association_source": "none",
    }


def test_step_schedule_activity_association_configs_read_shape_passthrough(
    patch_live_lookups,
):
    """A live read's expanded association_configs dict (custom_object/
    association_source/relationship_field/automation_variable) is accepted
    as-is, not just the friendlier author shape."""
    patients = load_fixture("objects/patients.json")
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "association_configs": [
                    {
                        "custom_object": {
                            "id": patients["id"],
                            "object_name": "Patients",
                        },
                        "association_source": "none",
                        "relationship_field": None,
                        "automation_variable": None,
                    }
                ],
            }
        )
    )
    configs = payload["steps"][0]["action_schedule_activity"]["association_configs"]
    assert configs == [
        {"custom_object_id": patients["id"], "association_source": "none"}
    ]


def test_steps_edit_schedule_activity_block_from_steps_get_is_unchanged(
    patch_live_lookups,
):
    """The block `steps get` prints carries `custom_object_id`; re-applying it
    unchanged must not null it (the server 400s on a null)."""
    import copy

    from kizen_builder.tools.automations import normalize_step_patch
    from kizen_builder.translate import live_to_payload

    raw = load_fixture("automations/activity_logged_schedule_activity.raw.json")
    payload = live_to_payload(raw)
    step = next(s for s in payload["steps"] if s["type"] == "schedule_activity")
    block = step["action_schedule_activity"]
    patch = {"action_schedule_activity": copy.deepcopy(block)}
    out = normalize_step_patch(
        patch, step["key"], "schedule_activity", payload, raw["custom_object"]["name"]
    )
    assert out["action_schedule_activity"] == block


@pytest.mark.parametrize(
    "entry",
    [
        {
            "custom_object_id": "8fa0a1cb-1111-4111-8111-111111111111",
            "association_source": "related_field",
            "relationship_field_id": "8fa0a1cb-2222-4222-8222-222222222222",
        },
        {
            "custom_object_id": "8fa0a1cb-1111-4111-8111-111111111111",
            "association_source": "record_variable",
            "automation_variable_name": "x",
        },
    ],
    ids=["related_field", "record_variable"],
)
def test_step_schedule_activity_association_configs_write_shape_passthrough(
    patch_live_lookups, entry
):
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "association_configs": [entry],
            }
        )
    )
    configs = payload["steps"][0]["action_schedule_activity"]["association_configs"]
    assert configs == [entry]


def test_step_schedule_activity_association_config_without_object_rejected(
    patch_live_lookups,
):
    spec = _schedule_activity_spec(
        {
            "activity_type_id": "11111111-1111-4111-8111-111111111111",
            "association_configs": [{"object": "patients"}, {"source": "none"}],
        }
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == "step 's1': " + (
        "schedule_activity association_configs entry 2 names no object: set "
        "'object' to the associated object's api_name, or 'custom_object_id' "
        "to its UUID."
    )


def test_step_schedule_activity_assigned_to_specific_role_uses_role_id(
    patch_live_lookups,
):
    """Regression for ticket 20260722-153607: the builder used to emit a
    bare `role` key, which the server silently ignores — `role_id` is the
    real wire key (confirmed against the public /api/docs/schema
    ScheduleActivityAssignmentRequest and a live 400)."""
    role_id = "33333333-3333-4333-8333-333333333333"
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "assigned_to": {"assignment_type": "specific_role", "role": role_id},
            }
        )
    )
    assigned_to = payload["steps"][0]["action_schedule_activity"]["assigned_to"]
    assert assigned_to == {"assignment_type": "specific_role", "role_id": role_id}


def test_step_schedule_activity_assigned_to_variable_is_wrapped(patch_live_lookups):
    """`variable` must be an {"name"|"id": ...} object per the public schema's
    VariableRequest — not the bare name string this codebase's other
    variable references use elsewhere."""
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "assigned_to": {
                    "assignment_type": "team_member_from_variable",
                    "variable": "assignee_var",
                },
            }
        )
    )
    assigned_to = payload["steps"][0]["action_schedule_activity"]["assigned_to"]
    assert assigned_to == {
        "assignment_type": "team_member_from_variable",
        "variable": {"name": "assignee_var"},
    }


def test_step_schedule_activity_plans_its_variable_binding(patch_live_lookups):
    payload = _build(
        _schedule_activity_spec(
            {
                "activity_type_id": "11111111-1111-4111-8111-111111111111",
                "target_variable": "activity_id",
                "variable_field_resolution": "update_if_blank",
            }
        )
    )
    action = payload["steps"][0]["action_schedule_activity"]
    assert action["target_variable"] == "activity_id"
    assert action["variable_field_resolution"] == "update_if_blank"


def test_step_schedule_activity_without_a_binding_sends_neither_key(
    patch_live_lookups,
):
    payload = _build(
        _schedule_activity_spec(
            {"activity_type_id": "11111111-1111-4111-8111-111111111111"}
        )
    )
    action = payload["steps"][0]["action_schedule_activity"]
    assert "target_variable" not in action
    assert "variable_field_resolution" not in action


@pytest.fixture
def schedule_activity_live(patch_live_lookups, monkeypatch):
    """Fixture `schedule_activity_target_variable` as a live automation on
    `patients`: step `sa` binds `act_a` (overwrite), `sb` binds `act_b`
    (update_if_blank)."""
    import kizen_builder.tools.planners.automations as ma

    patients = load_fixture("objects/patients.json")
    raw = load_fixture("automations/schedule_activity_target_variable.raw.json")
    raw["custom_object"] = {"id": patients["id"], "name": "patients"}
    for s in raw["steps"]:
        if s["step_type"] == "schedule_activity":
            for a in s["action_schedule_activity"]["association_configs"]:
                a["custom_object"] = {"id": patients["id"], "name": "patients"}
    listing = [*ma.list_automations(), {"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _schedule_activity_update_spec(raw: dict, **blocks: dict) -> dict:
    """The live automation's variables and schedule_activity steps as a spec
    carrying every id; `blocks` adds keys to the named step's block. Its
    association entry is in the write shape `steps get` prints."""
    patients = load_fixture("objects/patients.json")
    live = {
        s["action_schedule_activity"]["note"]: s
        for s in raw["steps"]
        if s["step_type"] == "schedule_activity"
    }
    variables = sorted(
        (s for s in raw["steps"] if s["step_type"] == "initialize_variable"),
        key=lambda s: s["order"],
    )
    steps: list[dict] = [
        {
            "key": f"v{n}",
            "id": s["id"],
            "parent_key": f"v{n - 1}" if n else None,
            "order": n,
            "step_type": "initialize_variable",
            "action_initialize_variable": {
                "variable": {
                    "name": s["action_initialize_variable"]["variable"]["name"],
                    "data_type": "string",
                    "is_array": False,
                },
                "sources": [],
            },
        }
        for n, s in enumerate(variables)
    ]
    for key, note in (("sa", "overwrite"), ("sb", "update_if_blank edited")):
        live_block = live[note]["action_schedule_activity"]
        steps.append(
            {
                "key": key,
                "id": live[note]["id"],
                "parent_key": steps[-1]["key"],
                "order": len(steps),
                "step_type": "schedule_activity",
                "action_schedule_activity": {
                    "activity_type_id": live_block["activity_type"]["id"],
                    "assigned_to": {"assignment_type": "owner"},
                    "association_configs": [
                        {
                            "custom_object_id": patients["id"],
                            "association_source": "context_record",
                        }
                    ],
                    "note": note,
                    **blocks.get(key, {}),
                },
            }
        )
    return {
        "api_name": raw["api_name"],
        "name": raw["name"],
        "type": "record_based",
        "target_object": "patients",
        "triggers": [
            {"trigger_type": "manual", "order": 0, "id": raw["triggers"][0]["id"]}
        ],
        "steps": steps,
    }


def _planned_schedule_blocks(spec: dict) -> tuple[dict, dict]:
    (op,) = plan_update_automation(spec).operations
    steps = {s["key"]: s for s in op.payload["steps"]}
    return (
        steps["sa"]["action_schedule_activity"],
        steps["sb"]["action_schedule_activity"],
    )


def test_plan_update_omitted_variable_binding_keeps_live(schedule_activity_live):
    """Before 2026-10-30 the PUT cleared `target_variable` and reset the
    resolution to `overwrite`."""
    spec = _schedule_activity_update_spec(schedule_activity_live)
    sa, sb = _planned_schedule_blocks(spec)
    assert (sa["target_variable"], sa["variable_field_resolution"]) == (
        "act_a",
        "overwrite",
    )
    assert (sb["target_variable"], sb["variable_field_resolution"]) == (
        "act_b",
        "update_if_blank",
    )
    (op,) = plan_update_automation(spec).operations
    assert {"sa", "sb"} <= set(op.preview["keeps_live"])


def test_plan_update_explicit_variable_binding_wins(schedule_activity_live):
    spec = _schedule_activity_update_spec(
        schedule_activity_live,
        sa={"target_variable": "act_b", "variable_field_resolution": "update_if_blank"},
        sb={"target_variable": None, "variable_field_resolution": "overwrite"},
    )
    sa, sb = _planned_schedule_blocks(spec)
    assert (sa["target_variable"], sa["variable_field_resolution"]) == (
        "act_b",
        "update_if_blank",
    )
    assert "target_variable" not in sb
    assert sb["variable_field_resolution"] == "overwrite"


def test_plan_update_schedule_activity_association_keeps_its_object(
    schedule_activity_live,
):
    """An update from a spec whose association entry carries
    `custom_object_id` plans that object, not a null the server 400s."""
    patients = load_fixture("objects/patients.json")
    for block in _planned_schedule_blocks(
        _schedule_activity_update_spec(schedule_activity_live)
    ):
        assert block["association_configs"] == [
            {"custom_object_id": patients["id"], "association_source": "context_record"}
        ]


# ---------------------------------------------------------------------------
# `folder` in a spec
# ---------------------------------------------------------------------------

ROOT_FOLDER = {"id": "44b300c0-ce2c-4c49-a427-44a25f85bfad", "name": "<business_root>"}
INTAKE_FOLDER = {"id": "6f0e8a52-2c1d-4b7e-9a3f-0d5c8e1b7a64", "name": "Intake"}


@pytest.fixture
def live_folders(patch_live_lookups, monkeypatch):
    """Two folders. The fixture `two_code_steps` sits at the root."""
    import kizen_builder.tools.planners.automations as ma

    folders = [ROOT_FOLDER, INTAKE_FOLDER]
    monkeypatch.setattr(ma, "_live_folders", lambda: folders)
    return folders


def _two_code_steps_spec(**extra) -> dict:
    return {
        "api_name": "test_two_code_steps",
        "name": "Test Two Code Steps",
        "type": "global",
        "steps": [],
        **extra,
    }


@pytest.mark.parametrize("folder", ["Intake", INTAKE_FOLDER["id"]])
def test_plan_create_puts_the_automation_in_the_spec_folder(live_folders, folder):
    spec = {"api_name": "new_in_folder", "name": "New", "type": "global"}
    (op,) = plan_create_automation({**spec, "folder": folder}).operations
    assert op.payload["folder_id"] == INTAKE_FOLDER["id"]
    assert op.preview["folder"] == "Intake"


def test_plan_create_without_a_folder_reads_no_folders(patch_live_lookups, monkeypatch):
    import kizen_builder.tools.planners.automations as ma

    monkeypatch.setattr(ma, "_live_folders", lambda: pytest.fail("folders read"))
    (op,) = plan_create_automation(
        {"api_name": "new_at_root", "name": "New", "type": "global"}
    ).operations
    assert "folder_id" not in op.payload
    assert "folder" not in op.preview


def test_plan_update_without_a_folder_sends_none(live_folders):
    """A PUT without `folder_id` keeps the live folder. Sending the one read
    would undo a move made since, and `folders/move` doesn't bump the
    revision `last_revision` checks."""
    (op,) = plan_update_automation(_two_code_steps_spec()).operations
    assert "folder_id" not in op.payload
    assert op.preview["folder"] == "<business_root>"


def test_plan_update_with_a_folder_moves_it(live_folders):
    (op,) = plan_update_automation(_two_code_steps_spec(folder="Intake")).operations
    assert op.payload["folder_id"] == INTAKE_FOLDER["id"]
    assert op.preview["folder"] == "<business_root> → Intake"


@pytest.fixture
def in_intake(live_folders, monkeypatch):
    """`two_code_steps`, read back from the Intake folder."""
    import kizen_builder.tools.planners.automations as ma

    def get_automation(api_name):
        got = fake_get_automation(api_name)
        return {**got, "raw": {**got["raw"], "folder": INTAKE_FOLDER}}

    monkeypatch.setattr(ma, "get_automation", get_automation)
    return live_folders


def test_plan_update_to_the_root_moves_it_out_of_its_folder(in_intake):
    spec = _two_code_steps_spec(folder="<business_root>")
    (op,) = plan_update_automation(spec).operations
    assert op.payload["folder_id"] == ROOT_FOLDER["id"]
    assert op.preview["folder"] == "Intake → <business_root>"


def test_a_move_between_two_folders_of_one_name_shows_their_ids(in_intake):
    twin = {"id": "9b1d4c2e-7a8f-4e3b-8c5d-1f2a3b4c5d6e", "name": "Intake"}
    in_intake.append(twin)
    (op,) = plan_update_automation(_two_code_steps_spec(folder=twin["id"])).operations
    assert op.preview["folder"] == "Intake (6f0e8a52) → Intake (9b1d4c2e)"


def test_a_folder_name_two_folders_share_is_refused(live_folders):
    twin = {"id": "9b1d4c2e-7a8f-4e3b-8c5d-1f2a3b4c5d6e", "name": "Intake"}
    live_folders.append(twin)
    with pytest.raises(PlanError) as e:
        plan_update_automation(_two_code_steps_spec(folder="Intake"))
    assert str(e.value) == (
        f"folder 'Intake' matches 2 folders; give its UUID: "
        f"{INTAKE_FOLDER['id']}, {twin['id']}"
    )
    (op,) = plan_update_automation(_two_code_steps_spec(folder=twin["id"])).operations
    assert op.payload["folder_id"] == twin["id"]


def test_an_unknown_folder_name_is_refused(live_folders):
    with pytest.raises(PlanError, match="folder 'Nowhere' not found. Available: "):
        plan_update_automation(_two_code_steps_spec(folder="Nowhere"))


@pytest.mark.parametrize(
    "folder, changes",
    [
        (None, []),
        ("<business_root>", []),
        (
            "Intake",
            [
                {
                    "path": "folder_id",
                    "before": ROOT_FOLDER["id"],
                    "after": INTAKE_FOLDER["id"],
                }
            ],
        ),
    ],
)
def test_diff_automation_shows_a_folder_change_only_when_the_spec_moves_it(
    live_folders, folder, changes
):
    spec = _two_code_steps_spec(**({"folder": folder} if folder else {}))
    diff = diff_automation(spec)["diff"]
    assert [d for d in diff if "folder" in d["path"]] == changes


# ---------------------------------------------------------------------------
# Branch groups, parallel branches, skipped conditions
# ---------------------------------------------------------------------------


def _s(key: str, parent: str | None, step_type: str, order: int, **kw: object) -> dict:
    return {
        "key": key,
        "parent_key": parent,
        "step_type": step_type,
        "order": order,
        "action_on_failure": "notify_pause",
        **kw,
    }


def _merged_condition_spec(**condition: object) -> dict:
    """The shape of fixture `merged_condition`: yes/no lanes rejoin at a
    merge step, and the tail hangs off the merge."""
    return {
        "api_name": "merged_condition",
        "name": "Merged Condition",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            _s(
                "check",
                None,
                "condition",
                0,
                is_branch_group_initiator=True,
                step_condition={"type": "custom_filter", "filter_config": NAME_IS_X},
                **condition,
            ),
            _s("wait_yes", "check", "delay", 1, parent_branch="yes"),
            _s("wait_no", "check", "delay", 2, parent_branch="no"),
            _s("merge", "check", "merge_branches", 3),
            _s("tail", "merge", "delay", 4),
        ],
    }


def test_merged_condition_payload(patch_live_lookups):
    by_key = {s["key"]: s for s in _build(_merged_condition_spec())["steps"]}
    assert by_key["check"]["is_branch_group_initiator"] is True
    assert by_key["merge"] == {
        "key": "merge",
        "parent_key": "check",
        "parent_yes_no": "",
        "parent_condition": "",
        "type": "merge_branches",
        "prefix": "step",
        "order": 3,
        "user_description": "",
        "action_on_failure": "notify_pause",
        "should_skip_execution": False,
        "goal_type": False,
    }
    assert by_key["tail"]["parent_key"] == "merge"
    for key in ("wait_yes", "merge", "tail"):
        assert "is_branch_group_initiator" not in by_key[key]


def test_merged_goal_payload(patch_live_lookups):
    spec = _merged_condition_spec()
    spec["steps"][0] = _s(
        "check",
        None,
        "goal",
        0,
        is_branch_group_initiator=True,
        step_goal={"wait_type": "delay", "delay_type": "minutes", "delay_amount": 5},
    )
    by_key = {s["key"]: s for s in _build(spec)["steps"]}
    assert by_key["check"]["type"] == "goal"
    assert by_key["check"]["is_branch_group_initiator"] is True
    assert by_key["merge"]["parent_key"] == "check"


@pytest.mark.parametrize("path", ["yes", "no"])
def test_skipped_condition_payload(patch_live_lookups, path):
    spec = _merged_condition_spec(
        should_skip_execution=True,
        continue_with_branch=path,
        error_notification_severity_level="warning",
    )
    check = _build(spec)["steps"][0]
    assert check["should_skip_execution"] is True
    assert check["continue_with_branch"] == path
    assert check["error_notification_severity_level"] == "warning"


def test_skipped_condition_without_branch_rejected():
    spec = _merged_condition_spec(should_skip_execution=True)
    with pytest.raises(ValueError, match="skipped condition 'check' needs"):
        AutomationDef.model_validate(spec)


@pytest.mark.parametrize("step_type", ["branch", "merge_branches", "next_or_finish"])
def test_configless_step_with_config_block_rejected(step_type):
    spec = _merged_condition_spec()
    merge = next(s for s in spec["steps"] if s["step_type"] == "merge_branches")
    merge.update(
        step_type=step_type, step_delay={"minutes": 5, "value_origin": "static"}
    )
    with pytest.raises(ValueError, match=f"'{step_type}' takes no config block"):
        AutomationDef.model_validate(spec)


def test_merged_condition_without_merge_step_fails_plan(patch_live_lookups):
    spec = _merged_condition_spec()
    spec["steps"] = spec["steps"][:3]
    with pytest.raises(PlanError, match="initiator 'check' has 0 merge_branches"):
        plan_create_automation(spec)


def test_merge_under_non_initiator_fails_plan(patch_live_lookups):
    spec = _merged_condition_spec()
    spec["steps"][0]["is_branch_group_initiator"] = False
    spec["steps"].append(_s("merge_2", "check", "merge_branches", 5))
    with pytest.raises(PlanError) as e:
        plan_create_automation(spec)
    for key in ("merge", "merge_2"):
        assert f"merge_branches step '{key}' has parent 'check'" in str(e.value)


def _loop_spec() -> dict:
    """The shape of fixture `loops`, built from a spec."""

    def var(key: str, parent: str | None, name: str, is_array: bool, order: int):
        variable = {"name": name, "data_type": "string", "is_array": is_array}
        block = {"sources": [], "variable": variable}
        if is_array:
            block["array_aggregation_mode"] = "add_all"
        return _s(
            key, parent, "initialize_variable", order, action_initialize_variable=block
        )

    def loop(key: str, parent: str, array: str, order: int):
        block = {"array_variable": array, "item_variable": f"{array}_item"}
        return _s(
            key, parent, "loop", order, is_branch_group_initiator=True, step_loop=block
        )

    return {
        "api_name": "loops",
        "name": "Loops",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            var("arr0", None, "arr0", True, 0),
            var("arr0_item", "arr0", "arr0_item", False, 1),
            var("arr1", "arr0_item", "arr1", True, 2),
            var("arr1_item", "arr1", "arr1_item", False, 3),
            loop("each", "arr1_item", "arr0", 4),
            _s(
                "check",
                "each",
                "condition",
                5,
                is_branch_group_initiator=True,
                step_condition={"type": "custom_filter", "filter_config": NAME_IS_X},
            ),
            _s("wait", "check", "delay", 6, parent_branch="yes"),
            _s("merge", "check", "merge_branches", 7),
            _s("next", "each", "next_or_finish", 8),
            loop("each_again", "next", "arr1", 9),
            _s("body", "each_again", "delay", 10),
            _s("next_again", "each_again", "next_or_finish", 11),
            _s("tail", "next_again", "delay", 12),
        ],
    }


def test_loop_spec_payload(patch_live_lookups):
    by_key = {s["key"]: s for s in _build(_loop_spec())["steps"]}
    assert by_key["each"]["step_loop"] == {
        "loop_type": "for_each_item",
        "array_variable": "arr0",
        "item_variable": "arr0_item",
    }
    assert by_key["each"]["is_branch_group_initiator"] is True
    for key in ("next",):
        assert not [k for k in by_key[key] if k.startswith("step_")]
        assert [k for k in by_key[key] if k.startswith("action_")] == [
            "action_on_failure"
        ]


def test_loop_spec_needs_its_step_loop():
    spec = _loop_spec()
    del spec["steps"][4]["step_loop"]
    with pytest.raises(ValueError, match="'loop' requires an 'step_loop' block"):
        AutomationDef.model_validate(spec)


def test_broken_loop_spec_fails_plan(patch_live_lookups):
    spec = _loop_spec()
    spec["steps"][8]["parent_key"] = "check"
    with pytest.raises(PlanError) as e:
        plan_create_automation(spec)
    assert "loop 'each' has 0 next_or_finish children" in str(e.value)
    assert "next_or_finish step 'next' has parent 'check'" in str(e.value)


def _var(key, parent, name, order, data_type="string", is_array=False, sources=()):
    variable = {"name": name, "data_type": data_type, "is_array": is_array}
    if data_type == "entity":
        variable["data_subtype"] = load_fixture("objects/patients.json")["id"]
    block = {"sources": list(sources), "variable": variable}
    if is_array:
        block["array_aggregation_mode"] = "add_all"
    return _s(
        key, parent, "initialize_variable", order, action_initialize_variable=block
    )


def _loop(key, parent, array, item, order, **kw):
    block = {"array_variable": array, "item_variable": item}
    return _s(key, parent, "loop", order, step_loop=block, **kw)


_STRINGS = [{"source_type": "static", "source_subtype": "string", "value": ["a", "b"]}]


def _authored_loop_spec(steps: list[dict], record_based: bool = True) -> dict:
    for i, s in enumerate(steps):
        s["order"] = i
    spec = {
        "api_name": "authored_loop",
        "name": "Authored Loop",
        "type": "record_based" if record_based else "global",
        "steps": steps,
    }
    if record_based:
        spec["target_object"] = "patients"
    return spec


def _string_loop_steps() -> list[dict]:
    return [
        _var("arr", None, "arr", 0, is_array=True, sources=_STRINGS),
        _var("item", "arr", "arr_item", 0),
        _loop("each", "item", "arr", "arr_item", 0),
        _s("body", "each", "delay", 0),
        _s("next", "each", "next_or_finish", 0),
        _s("after", "next", "delay", 0),
    ]


def _nested_loops(
    depth: int, root_parent: str | None = None, arrays: list[str] | None = None
) -> list[dict]:
    """`depth` loops, each the body of the one before, and a delay then an
    `exit_loop` in the innermost body. Each loop iterates its entry in
    `arrays` (by default a different array per level) through its own item
    variable."""
    arrays = arrays or [f"arr{n}" for n in range(depth)]
    steps: list[dict] = []
    parent = root_parent
    for name in dict.fromkeys(arrays):
        steps.append(_var(name, parent, name, 0, is_array=True, sources=_STRINGS))
        parent = name
    for n in range(depth):
        steps.append(_var(f"item{n}", parent, f"item{n}", 0))
        parent = f"item{n}"
    closers = []
    for n, name in enumerate(arrays):
        steps.append(_loop(f"l{n}", parent, name, f"item{n}", 0))
        closers.append(_s(f"n{n}", f"l{n}", "next_or_finish", 0))
        parent = f"l{n}"
    steps.append(_s("inner", parent, "delay", 0))
    steps.append(_s("leave", "inner", "exit_loop", 0))
    return steps + closers[::-1]


def _built_steps(spec: dict) -> dict[str, dict]:
    return {s["key"]: s for s in _build(spec)["steps"]}


def _preview(spec: dict) -> dict:
    return plan_create_automation(spec).operations[0].preview


def _fan_out_lines(preview: dict) -> list[str]:
    """The preview's warnings minus the ones about raw condition rules."""
    return [w for w in preview.get("warnings", []) if "parallel children" in w]


@pytest.mark.parametrize("flag", [None, False, True])
def test_loop_is_always_sent_as_an_initiator(patch_live_lookups, flag):
    """The server stores true on a loop whatever is sent (confirmed live
    2026-10-27), so the builder sends true and `diff` shows no flip."""
    steps = _string_loop_steps()
    if flag is not None:
        steps[2]["is_branch_group_initiator"] = flag
    by_key = _built_steps(_authored_loop_spec(steps, record_based=False))
    assert by_key["each"]["is_branch_group_initiator"] is True
    assert [k for k, s in by_key.items() if "is_branch_group_initiator" in s] == [
        "each"
    ]


def test_string_array_loop_spec(patch_live_lookups):
    spec = _authored_loop_spec(_string_loop_steps(), record_based=False)
    by_key = _built_steps(spec)
    assert by_key["each"]["step_loop"] == {
        "loop_type": "for_each_item",
        "array_variable": "arr",
        "item_variable": "arr_item",
    }
    assert by_key["item"]["action_initialize_variable"]["sources"] == []
    assert by_key["after"]["parent_key"] == "next"
    assert "warnings" not in _preview(spec)


def test_record_array_loop_over_search_records(patch_live_lookups):
    steps = [
        _var("recs", None, "recs", 0, data_type="entity", is_array=True),
        _var("rec", "recs", "recs_item", 0, data_type="entity"),
        _s(
            "find",
            "rec",
            "search_records",
            0,
            action_search_records={
                "custom_object": "patients",
                "filter_type": "all_records",
                "destination_variable": "recs",
            },
        ),
        _loop("each", "find", "recs", "recs_item", 0),
        _s("body", "each", "delay", 0),
        _s("next", "each", "next_or_finish", 0),
    ]
    spec = _authored_loop_spec(steps)
    by_key = _built_steps(spec)
    assert by_key["find"]["action_search_records"]["destination_variable"] == {
        "name": "recs"
    }
    assert by_key["each"]["step_loop"]["array_variable"] == "recs"
    assert "warnings" not in _preview(spec)


def test_loop_on_a_condition_yes_branch(patch_live_lookups):
    steps = _string_loop_steps()[:5]
    check = _s(
        "check",
        "item",
        "condition",
        0,
        step_condition={"type": "custom_filter", "filter_config": NAME_IS_X},
    )
    steps[2].update(parent_key="check", parent_branch="yes")
    other = _s("other", "check", "delay", 0, parent_branch="no")
    spec = _authored_loop_spec([*steps[:2], check, *steps[2:], other])
    by_key = _built_steps(spec)
    assert by_key["each"]["parent_yes_no"] == "yes"
    assert by_key["each"]["is_branch_group_initiator"] is True
    assert _fan_out_lines(_preview(spec)) == []


def test_nested_loops_with_an_exit_loop(patch_live_lookups):
    spec = _authored_loop_spec(_nested_loops(2), record_based=False)
    by_key = _built_steps(spec)
    assert by_key["l1"]["parent_key"] == "l0"
    assert by_key["inner"]["parent_key"] == "l1"
    assert (by_key["n0"]["parent_key"], by_key["n1"]["parent_key"]) == ("l0", "l1")
    assert by_key["leave"]["prefix"] == "step"
    assert "warnings" not in _preview(spec)


def _exit(spec: dict) -> dict:
    return next(s for s in spec["steps"] if s["step_type"] == "exit_loop")


@pytest.mark.parametrize(
    "block, sent",
    [
        (None, {"step": "l1"}),
        ({}, {"step": "l1"}),
        ({"loop_to_exit": "l0"}, {"step": "l0"}),
        ({"step": "l0"}, {"step": "l0"}),
    ],
    ids=["no-block", "empty", "loop_to_exit", "wire-step"],
)
def test_exit_loop_sends_its_loop_key(patch_live_lookups, block, sent):
    """Omitted, the target is the innermost loop around the step, as Kizen's
    builder writes it (confirmed live 2026-11-11)."""
    spec = _authored_loop_spec(_nested_loops(2), record_based=False)
    if block is not None:
        _exit(spec)["action_exit_loop"] = block
    assert _built_steps(spec)["leave"]["action_exit_loop"] == sent


def test_exit_loop_with_both_target_spellings_is_refused():
    """`step` is the wire spelling of `loop_to_exit`; with both set, one would
    silently win."""
    spec = _authored_loop_spec(_nested_loops(2), record_based=False)
    _exit(spec)["action_exit_loop"] = {"loop_to_exit": "l0", "step": "l1"}
    with pytest.raises(ValueError, match="'loop_to_exit' or 'step', not both"):
        AutomationDef.model_validate(spec)


_LOOPS_AROUND = "(loops around it: l1, l0)"


@pytest.mark.parametrize(
    "target", ["inner", "nope", "n1"], ids=["delay", "unknown", "next_or_finish"]
)
def test_exit_loop_aimed_at_no_loop_around_it_fails_plan(patch_live_lookups, target):
    spec = _authored_loop_spec(_nested_loops(2), record_based=False)
    _exit(spec)["action_exit_loop"] = {"loop_to_exit": target}
    with pytest.raises(SpecProblems) as e:
        _build(spec)
    assert [f.message for f in e.value.errors] == [
        f"exit_loop step 'leave' exits '{target}', which is not a loop around it "
        + _LOOPS_AROUND
    ]


def test_exit_loop_aimed_at_a_loop_it_is_not_inside_fails_plan(patch_live_lookups):
    """`again` is a loop after `each`, not around `leave`."""
    steps = [
        _var("arr2", None, "arr2", 0, is_array=True, sources=_STRINGS),
        _var("item2", "arr2", "arr2_item", 0),
        *_string_loop_steps(),
        _s("leave", "body", "exit_loop", 0),
        _loop("again", "after", "arr2", "arr2_item", 0),
        _s("again_next", "again", "next_or_finish", 0),
    ]
    steps[2]["parent_key"] = "item2"
    spec = _authored_loop_spec(steps, record_based=False)
    _exit(spec)["action_exit_loop"] = {"loop_to_exit": "again"}
    with pytest.raises(SpecProblems) as e:
        _build(spec)
    assert [f.message for f in e.value.errors] == [
        "exit_loop step 'leave' exits 'again', which is not a loop around it "
        "(loops around it: each)"
    ]


def test_exit_loop_outside_a_loop_fails_plan(patch_live_lookups):
    steps = [*_string_loop_steps(), _s("leave", "after", "exit_loop", 0)]
    with pytest.raises(SpecProblems) as e:
        _build(_authored_loop_spec(steps, record_based=False))
    assert [f.message for f in e.value.errors] == [
        "exit_loop step 'leave' is not inside a loop body (server 400s otherwise)"
    ]


def test_steps_after_an_exit_loop_warn(patch_live_lookups):
    """Kizen saves them, and a run never reaches them (confirmed live
    2026-11-11)."""
    steps = [*_nested_loops(2), _s("dead", "leave", "delay", 0)]
    spec = _authored_loop_spec(steps, record_based=False)
    assert _preview(spec)["warnings"] == [
        "steps after exit_loop step 'leave' never run: dead"
    ]


@pytest.fixture
def nested_live(patch_live_lookups, monkeypatch):
    """The UI-built `nested_loops` capture, served as the live automation."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/nested_loops.raw.json")
    listing = [*ma.list_automations(), {"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _capture_spec(raw: dict) -> dict:
    """A spec reproducing a captured automation step for step, ids and kept
    keys included, from its translation."""
    from kizen_builder.translate import live_to_payload

    payload = live_to_payload(raw)
    raw_steps = {s["id"]: s for s in raw["steps"]}
    raw_triggers = {t["id"]: t for t in raw["triggers"]}
    declared = {
        s["action_initialize_variable"]["variable"]["name"]: s[
            "action_initialize_variable"
        ]["variable"]
        for s in payload["steps"]
        if s["type"] == "initialize_variable"
    }
    steps = []
    for w in payload["steps"]:
        step = {
            "id": w["id"],
            "key": w["key"],
            "parent_key": w["parent_key"],
            "parent_branch": w["parent_yes_no"] or None,
            "step_type": w["type"],
            "order": w["order"],
            "description": w["description"],
            "is_branch_group_initiator": w["is_branch_group_initiator"],
            **_live_step_keys(raw_steps[w["id"]]),
        }
        field = _block_field_for(w["type"])
        if field in w:
            step[field] = dict(w[field])
        if w["type"] == "update_variable":
            step[field]["variable"] = declared[w[field]["variable"]]
        steps.append(step)
    return {
        "name": raw["name"],
        "api_name": raw["api_name"],
        "type": raw["type"],
        "triggers": [
            {
                "id": t["id"],
                "trigger_type": t["type"],
                "order": t["order"],
                **_live_step_keys(raw_triggers[t["id"]]),
            }
            for t in payload["triggers"]
        ],
        "steps": steps,
    }


def test_diff_of_the_unchanged_exit_loop_capture_is_empty(nested_live):
    """The target reads back as the outer loop's id and is sent as its key."""
    spec = _capture_spec(nested_live)
    assert _exit(spec)["action_exit_loop"] == {"step": "s04_loop"}
    assert diff_automation(spec)["diff"] == []


def test_diff_shows_an_exit_loop_retarget(nested_live):
    spec = _capture_spec(nested_live)
    _exit(spec)["action_exit_loop"] = {"loop_to_exit": "s05_loop"}
    assert [
        (d["path"].rsplit(".", 1)[-1], d["before"], d["after"])
        for d in diff_automation(spec)["diff"]
    ] == [("step", "48f7ef88", "74853a4b")]


@pytest.mark.parametrize(
    "block, sent, kept",
    [
        (None, {"step": "s04_loop"}, True),
        ({}, {"step": "s04_loop"}, True),
        ({"loop_to_exit": "s05_loop"}, {"step": "s05_loop"}, False),
    ],
    ids=["no-block", "empty", "retarget"],
)
def test_update_keeps_the_live_exit_target(nested_live, block, sent, kept):
    """A PUT that echoes the id read back 400s (confirmed live 2026-11-11), so
    the kept target goes as the loop's key."""
    spec = _capture_spec(nested_live)
    leave = _exit(spec)
    if block is None:
        del leave["action_exit_loop"]
    else:
        leave["action_exit_loop"] = block
    (op,) = plan_update_automation(spec).operations
    (wire,) = [s for s in op.payload["steps"] if s["type"] == "exit_loop"]
    assert wire["action_exit_loop"] == sent
    assert (leave["key"] in op.preview.get("keeps_live", [])) is kept


def test_update_refuses_a_kept_exit_target_the_spec_has_no_loop_for(nested_live):
    """The outer loop goes without its `id`, so the target kept from live is
    an id no spec step carries; sent, it's the 400 a PUT echoing an id gets."""
    spec = _capture_spec(nested_live)
    del next(s for s in spec["steps"] if s["key"] == "s04_loop")["id"]
    del _exit(spec)["action_exit_loop"]
    with pytest.raises(PlanError) as e:
        plan_update_automation(spec)
    assert str(e.value) == (
        "invalid automation graph:\n  - exit_loop step 's09_exit_loop' keeps its "
        "live target, loop 'For each item in 'loop_1'' "
        "(48f7ef88-d047-412b-bbe8-c2a90c781463), which the spec has no step for "
        "by id; set action_exit_loop.loop_to_exit (loops around it: s05_loop, "
        "s04_loop)"
    )


def test_update_keeps_a_live_null_exit_target_null(nested_live):
    raw = copy.deepcopy(nested_live)
    next(s for s in raw["steps"] if s["step_type"] == "exit_loop")[
        "action_exit_loop"
    ] = {"step": None}
    nested_live.clear()
    nested_live.update(raw)
    spec = _capture_spec(nested_live)
    assert _exit(spec)["action_exit_loop"] == {}
    (op,) = plan_update_automation(spec).operations
    (wire,) = [s for s in op.payload["steps"] if s["type"] == "exit_loop"]
    assert wire["action_exit_loop"] == {}
    assert "keeps_live" not in op.preview


def test_loop_with_two_body_lanes_still_warns(patch_live_lookups):
    steps = [*_string_loop_steps(), _s("other_lane", "each", "delay", 0)]
    assert _preview(_authored_loop_spec(steps))["warnings"] == [
        "step 'each' has 2 parallel children but is a 'loop', not a 'branch'; "
        "put a 'branch' step in front of the fan-out"
    ]


def test_loop_nested_past_three_is_refused(patch_live_lookups):
    """Kizen's builder holds three levels. The API accepts more, so this is
    the CLI's own rule, checked at plan time."""
    assert "warnings" not in _preview(_authored_loop_spec(_nested_loops(3), False))
    with pytest.raises(SpecProblems) as e:
        _build(_authored_loop_spec(_nested_loops(5), False))
    assert [f.message for f in e.value.errors] == [
        f"loop 'l{n}' is nested {n + 1} levels deep; Kizen's builder allows at "
        "most three. The API accepts deeper loops, but the CLI refuses them so "
        "the automation stays editable in the UI."
        for n in (3, 4)
    ]


def test_loop_after_a_next_or_finish_is_not_nested_in_that_loop(patch_live_lookups):
    """`again` follows the innermost loop of three, so it is three deep, not four."""
    steps = [
        _var("again_arr", None, "again_arr", 0, is_array=True, sources=_STRINGS),
        _var("again_item", "again_arr", "again_item", 0),
        *_nested_loops(3, root_parent="again_item"),
        _loop("again", "n2", "again_arr", "again_item", 0),
        _s("again_next", "again", "next_or_finish", 0),
    ]
    assert "warnings" not in _preview(_authored_loop_spec(steps, False))


def _same_array_problem(key: str, array: str, outer: str) -> str:
    return (
        f"loop '{key}' iterates '{array}', which loop '{outer}' around it already "
        "iterates; Kizen's builder needs a different array variable at each level. "
        "The API accepts it, but the CLI refuses it so the automation stays "
        "editable in the UI."
    )


@pytest.mark.parametrize(
    ("arrays", "problem"),
    [
        (["a", "a"], ("l1", "a", "l0")),
        (["a", "b", "a"], ("l2", "a", "l0")),
    ],
    ids=["outer_and_inner", "two_levels_down"],
)
def test_nested_loop_over_an_array_already_iterated_is_refused(
    patch_live_lookups, arrays, problem
):
    spec = _authored_loop_spec(_nested_loops(len(arrays), arrays=arrays), False)
    with pytest.raises(SpecProblems) as e:
        _build(spec)
    assert [f.message for f in e.value.errors] == [_same_array_problem(*problem)]


def test_loops_over_one_array_in_sequence_build(patch_live_lookups):
    """The second loop hangs off the first's next_or_finish: not nested."""
    variables, loop = _string_loop_steps()[:2], _string_loop_steps()[2:]
    loop[0]["parent_key"] = "again_item"
    steps = [
        *variables,
        _var("again_item", "item", "again_item", 0),
        *loop,
        _loop("again", "after", "arr", "again_item", 0),
        _s("again_body", "again", "delay", 0),
        _s("again_next", "again", "next_or_finish", 0),
    ]
    by_key = _built_steps(_authored_loop_spec(steps, False))
    assert by_key["again"]["step_loop"]["array_variable"] == "arr"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("continue_with_branch", "maybe"),
        ("error_notification_severity_level", "fatal"),
        ("is_initiator", True),
    ],
)
def test_new_step_fields_rejected_when_malformed(field, value):
    spec = _merged_condition_spec(**{field: value})
    with pytest.raises(ValueError, match=field):
        AutomationDef.model_validate(spec)


def _branching_test_spec() -> dict:
    """Step for step, the UI-built fixture `branching_test`: an unmerged
    branch, a merged one with a branch after its merge, and merged and
    unmerged branches nested inside that. References are the fixture's own
    UUIDs, so the spec diffs against the fixture itself."""
    raw = load_fixture("automations/branching_test.raw.json")
    live = sorted(raw["steps"], key=lambda s: s["order"])
    automation_id = live[3]["action_start_automation"]["automations"][0]["id"]
    string_obj = live[12]["action_search_records"]["custom_object"]["id"]
    uuid_obj = live[17]["action_search_records"]["custom_object"]["id"]
    create_obj = live[18]["action_create_related_entity"]["target_custom_object"]
    script = live[11]["action_code_step"]["script"]

    def array_var(name: str, data_type: str, mode: str) -> dict:
        return {
            "variable": {"name": name, "data_type": data_type, "is_array": True},
            "sources": [],
            "array_aggregation_mode": mode,
            "deduplicate_array": False,
        }

    def search(obj: str, var: str) -> dict:
        return {
            "custom_object": obj,
            "filter_type": "all_records",
            "destination_variable": var,
        }

    code = {"runtime": "python-3-13", "script": script, "inputs": [], "outputs": []}
    steps = [
        _s("init_strings", None, "initialize_variable", 0,
           action_initialize_variable=array_var("string_arr", "string", "add_all")),
        _s("init_uuids", "init_strings", "initialize_variable", 1,
           action_initialize_variable=array_var("uuid_arr", "uuid", "add_first_non_blank")),
        _s("parallel", "init_uuids", "branch", 2, user_description="Not Merging Branches"),
        _s("start_other", "parallel", "start_automation", 3,
           action_start_automation={"record_source": "global", "automation_ids": [automation_id]}),
        _s("set_strings", "parallel", "update_variable", 4, action_update_variable={
            "variable": {"name": "string_arr", "data_type": "string"},
            "sources": [{"source_type": "static", "source_subtype": "string",
                         "value": ["Stuff", "Things"], "array_separator": "comma"}],
            "array_aggregation_mode": "add_all",
            "deduplicate_array": False,
        }),
        _s("group", "set_strings", "branch", 5, is_branch_group_initiator=True,
           user_description="Branches that merge"),
        _s("group_merge", "group", "merge_branches", 6),
        _s("after_merge", "group_merge", "branch", 7, is_branch_group_initiator=True),
        _s("after_merge_merge", "after_merge", "merge_branches", 8),
        _s("done", "after_merge_merge", "stop_execution", 9,
           action_stop_execution={"action": "stop_and_complete", "notify": False}),
        _s("nested_unmerged", "after_merge", "branch", 10),
        _s("code_a", "nested_unmerged", "code_step", 11, action_code_step=code),
        _s("search_strings", "nested_unmerged", "search_records", 12,
           action_search_records=search(string_obj, "string_arr")),
        _s("nested_merged", "after_merge", "branch", 13, is_branch_group_initiator=True),
        _s("nested_merged_merge", "nested_merged", "merge_branches", 14),
        _s("code_b", "nested_merged", "code_step", 15, action_code_step=code),
        _s("llm", "nested_merged", "call_llm", 16, user_description="things",
           action_call_llm={
               "model_name": "kizen/pro",
               "prompt": "stuff",
               "merge_field_validation": "default_to_unknown",
               "is_advanced": False,
               "destinations": [{"variable": "string_arr",
                                 "conflict_resolution": "overwrite_except_null"}],
           }),
        _s("search_uuids", "group", "search_records", 17,
           action_search_records=search(uuid_obj, "uuid_arr")),
        _s("create", "group", "create_related_entity", 18,
           action_create_related_entity={
               "new_entity_name": "thing 1",
               "new_entity_name_html": "<p>thing 1</p>",
               "new_entity_owner_type": "newly_assigned_owner",
               "new_entity_owner_sub_type": "round_robin_any_role",
               "target_custom_object": create_obj["id"],
           }),
    ]  # fmt: skip
    return {
        "api_name": "branching_test",
        "name": "Branching Test",
        "type": "global",
        "steps": steps,
    }


def test_branching_test_transcription_diffs_only_by_noise(
    patch_live_lookups, monkeypatch
):
    """The spec reproduces the UI-built graph, the Kizen AI app included.
    What's left is noise any spec shows: server-written descriptions, and the
    append default its id-less array update gets as a new step."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/branching_test.raw.json")
    monkeypatch.setattr(
        ma, "list_automations", lambda: [{"api_name": raw["api_name"], "id": raw["id"]}]
    )
    # The fixture's business has its own Kizen AI install.
    llm = next(s["action_call_llm"] for s in raw["steps"] if s.get("action_call_llm"))
    _serve_llm_catalog(monkeypatch, kizen=llm["business_plugin_app"]["id"])
    structural = [
        d
        for d in diff_automation(_branching_test_spec())["diff"]
        if d["path"].rsplit(".", 1)[-1] != "description"
    ]
    assert structural == [
        {
            "path": "steps.59a9f2a6.action_update_variable.value_resolution",
            "before": "<absent>",
            "after": "add_only",
        }
    ]


def test_branching_test_payload_shape(patch_live_lookups):
    steps = {s["key"]: s for s in _build(_branching_test_spec())["steps"]}
    initiators = {k for k, s in steps.items() if s.get("is_branch_group_initiator")}
    assert initiators == {"group", "after_merge", "nested_merged"}
    for key in ("parallel", "group", "group_merge", "nested_unmerged"):
        blocks = set(steps[key]) - {"action_on_failure"}
        assert not any(k.startswith(("action_", "step_")) for k in blocks)
    assert steps["after_merge"]["parent_key"] == "group_merge"


def test_fan_out_without_branch_step_warns(patch_live_lookups):
    spec = _branching_test_spec()
    for s in spec["steps"]:
        if s["key"] == "parallel":
            s.update(step_type="delay", step_delay={})
    preview = plan_create_automation(spec).operations[0].preview
    assert preview["warnings"] == [
        "step 'parallel' has 2 parallel children but is a 'delay', not a "
        "'branch'; put a 'branch' step in front of the fan-out"
    ]


@pytest.mark.parametrize(
    "spec", [_merged_condition_spec(), BRANCHING_SPEC], ids=["merged", "yes_no"]
)
def test_no_fan_out_warning_for_branch_or_condition_children(patch_live_lookups, spec):
    preview = plan_create_automation(spec).operations[0].preview
    assert _fan_out_lines(preview) == []


# ---------------------------------------------------------------------------
# Honoured keys: a spec key the builder doesn't read is a plan-time error
# ---------------------------------------------------------------------------


def _one_step_spec(step_type: str, block: dict) -> dict:
    return {
        "api_name": "honoured_test",
        "name": "Honoured Test",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "only",
                "step_type": step_type,
                "order": 0,
                "parent_key": None,
                _block_field_for(step_type): block,
            }
        ],
    }


_CRE_WITH_FIELDS_TO_SET = {
    "target_object": "patients",
    "new_entity_name": "Follow-up",
    "fields_to_set": {"status": "open"},
}


def test_unread_step_key_is_a_plan_error(patch_live_lookups):
    """`fields_to_set` exists nowhere in the planner and on no Kizen
    environment: it used to plan, apply and report success without reaching
    the wire."""
    spec = _one_step_spec("create_related_entity", _CRE_WITH_FIELDS_TO_SET)
    with pytest.raises(PlanError) as e:
        _build(spec)
    msg = str(e.value)
    assert "step 'only' action_create_related_entity" in msg
    assert "fields_to_set" in msg
    assert "target_custom_object" in msg  # the honoured set is listed


def test_unread_trigger_key_is_a_plan_error(patch_live_lookups):
    spec = {
        **_one_step_spec("delay", {"days": 1}),
        "triggers": [
            {
                "trigger_type": "activity_logged",
                "order": 1,
                "trigger_activity_logged": {"activity_type_name": "Call"},
            }
        ],
    }
    with pytest.raises(PlanError, match="trigger_activity_logged: activity_type_name"):
        _build(spec)


def test_pass_through_builders_accept_any_key(patch_live_lookups):
    """`delay` forwards its whole block, so the CLI drops nothing."""
    payload = _build(_one_step_spec("delay", {"days": 1, "not_a_delay_key": 2}))
    assert payload["steps"][0]["step_delay"]["not_a_delay_key"] == 2


def test_unread_key_fails_before_the_plan_renders(patch_live_lookups):
    from typer.testing import CliRunner

    import kizen_builder.cli as cli

    spec = _one_step_spec("create_related_entity", _CRE_WITH_FIELDS_TO_SET)
    result = CliRunner().invoke(
        cli.app, ["automations", "create", "--dry-run"], input=json.dumps(spec)
    )
    assert result.exit_code == 1
    assert (
        "spec error: step 'only' action_create_related_entity.fields_to_set: "
        "unknown key"
    ) in result.stderr
    assert result.stdout == ""

    result = CliRunner().invoke(
        cli.app,
        ["automations", "create", "--dry-run", "--json"],
        input=json.dumps(spec),
    )
    assert result.exit_code == 1
    (error,) = json.loads(result.stdout)["errors"]
    assert error["path"] == "action_create_related_entity.fields_to_set"


def test_create_related_entity_reads_target_object_as_target_custom_object(
    patch_live_lookups,
):
    patients = load_fixture("objects/patients.json")
    spec = _one_step_spec(
        "create_related_entity",
        {"target_object": "patients", "new_entity_name": "Follow-up"},
    )
    action = _build(spec)["steps"][0]["action_create_related_entity"]
    assert action["target_custom_object"] == patients["id"]


def test_create_related_entity_field_values_is_a_plan_error(patch_live_lookups):
    """Kizen accepts `field_values` and stores nothing (confirmed live
    2026-10-05), so it is an unread key like any other."""
    from kizen_builder.tools.automations import build_wire_step

    block = {
        "target_custom_object": "patients",
        "new_entity_name": "Follow-up",
        "field_values": [{"field": "status", "value": "open"}],
    }
    spec = _one_step_spec("create_related_entity", block)
    with pytest.raises(PlanError, match="field_values would be silently dropped"):
        _build(spec)
    with pytest.raises(PlanError, match="field_values would be silently dropped"):
        build_wire_step(spec["steps"][0], _LIVE_PAYLOAD, "patients")


@pytest.mark.parametrize(
    "step_type, block, key",
    [
        (
            "call_llm",
            {"model_name": "kizen/pro", "prompt": "Hi"},
            "is_model_deprecated",
        ),
        (
            "plugin_code_step",
            {
                "plugin_app_api_name": "example_plugin",
                "action_step_api_name": "convert_to_pdf",
            },
            "automation_action_config",
        ),
    ],
)
def test_a_spec_setting_a_release_key_is_refused(
    patch_live_lookups, step_type, block, key
):
    """Read but never sent (API-only and kept by Kizen, or read-only), so a
    spec or `steps edit` that sets one would change nothing."""
    from kizen_builder.tools.automations import normalize_step_patch

    block = {**block, key: "update_if_blank"}
    with pytest.raises(PlanError, match=f"{key} would be silently dropped"):
        _build(_one_step_spec(step_type, block))
    patch = {_block_field_for(step_type): block}
    with pytest.raises(PlanError, match=f"{key} would be silently dropped"):
        normalize_step_patch(patch, "edited", step_type, _LIVE_PAYLOAD, "patients")


def test_create_related_entity_needs_only_target_custom_object(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step

    patients = load_fixture("objects/patients.json")
    spec = _one_step_spec(
        "create_related_entity",
        {"target_custom_object": "patients", "new_entity_name": "Follow-up"},
    )
    action = _build(spec)["steps"][0]["action_create_related_entity"]
    assert action["target_custom_object"] == patients["id"]
    step = build_wire_step(spec["steps"][0], _LIVE_PAYLOAD, "patients")
    action = step["action_create_related_entity"]
    assert action["target_custom_object"] == patients["id"]


def test_create_related_entity_without_a_target_names_both_keys():
    spec = _one_step_spec("create_related_entity", {"new_entity_name": "Follow-up"})
    with pytest.raises(ValueError, match="'target_custom_object'.*'target_object'"):
        AutomationDef.model_validate(spec)


def test_every_wired_builder_declares_its_keys():
    undeclared = [
        f"{kind} {name}"
        for kind, registry in (("step", _STEP_BUILDERS), ("trigger", _TRIGGER_BUILDERS))
        for name, builder in registry.items()
        if not hasattr(builder, "honoured_keys")
    ]
    assert undeclared == [], (
        f"declare each builder's keys with @honours(...) or @honours_all: {undeclared}"
    )


@pytest.mark.parametrize(
    "builder",
    sorted(
        {
            b
            for b in [*_STEP_BUILDERS.values(), *_TRIGGER_BUILDERS.values()]
            if b.honoured_keys is not None
        },
        key=lambda b: b.__name__,
    ),
    ids=lambda b: b.__name__,
)
def test_declared_keys_match_what_the_builder_reads(builder):
    """A key read but not declared is rejected although it works; a key
    declared but no longer read slips through and is dropped."""
    assert set(builder.honoured_keys) == builder_keys.declarable(builder.__name__)


@pytest.mark.parametrize(
    "path",
    sorted((FIXTURES / "automations").glob("*.raw.json")),
    ids=lambda p: p.name.removesuffix(".raw.json"),
)
def test_every_captured_read_key_is_classified(path):
    """A read key that is null in every capture today would make `translate`
    refuse the automation the day it is set. Declare it: honoured if the
    builder should carry it, `unsent_on_read` if it must not be sent."""
    assert builder_keys.unclassified_read_keys(json.loads(path.read_text())) == set()


# No captured fixture has these; test_uncaptured_builder_output_replans_unchanged
# re-plans their output instead.
_UNCAPTURED = {"notify_member_via_email", "notify_member_via_text"}


def _wire_blocks() -> list:
    from kizen_builder.translate import live_to_payload

    params = []
    for path in sorted((FIXTURES / "automations").glob("*.raw.json")):
        raw = json.loads(path.read_text())
        payload = live_to_payload(raw)
        target = (raw.get("custom_object") or {}).get("name")
        name = path.name.removesuffix(".raw.json")
        for kind, entries, builders, cfg in (
            ("step", payload["steps"], _STEP_BUILDERS, _block_field_for),
            ("trigger", payload["triggers"], _TRIGGER_BUILDERS, trigger_config_field),
        ):
            for e in entries:
                if e["type"] in builders:
                    block = e.get(cfg(e["type"])) or {}
                    id_ = f"{name}-{e['key']}"
                    params.append(
                        pytest.param(kind, e["type"], block, payload, target, id=id_)
                    )
    return params


_WIRE_BLOCKS = _wire_blocks()


def test_wire_blocks_cover_every_wired_type():
    steps = {p.values[1] for p in _WIRE_BLOCKS if p.values[0] == "step"}
    triggers = {p.values[1] for p in _WIRE_BLOCKS if p.values[0] == "trigger"}
    assert set(_STEP_BUILDERS) - steps == _UNCAPTURED
    assert set(_TRIGGER_BUILDERS) - triggers == set()


def test_builder_output_passes_the_check():
    """Idempotence: every wire block the translator emits from a captured
    automation — what `steps get` and `automations show` print — re-plans
    without a rejected key, so a copied block can be re-applied."""
    for p in _WIRE_BLOCKS:
        kind, block_type, block, _, _ = p.values
        builders = _STEP_BUILDERS if kind == "step" else _TRIGGER_BUILDERS
        _reject_unhonoured_keys(builders[block_type], block, p.id)


@pytest.mark.parametrize(
    "step_type, block",
    [
        (
            "notify_member_via_email",
            {
                "team_member": {"type": "owner"},
                "cc_team_member": {"type": "employee", "employee": {"id": "e-1"}},
                "email_template_id": "11111111-1111-1111-1111-111111111111",
            },
        ),
        (
            "notify_member_via_text",
            {
                "team_member": {"type": "employee", "employee_id": "e-1"},
                "content": "Reminder",
                "message_template_id": "22222222-2222-2222-2222-222222222222",
            },
        ),
    ],
)
def test_uncaptured_builder_output_replans_unchanged(
    patch_live_lookups, step_type, block
):
    cfg = _block_field_for(step_type)
    wire = _build(_one_step_spec(step_type, block))["steps"][0][cfg]
    assert _build(_one_step_spec(step_type, wire))["steps"][0][cfg] == wire


# Intended differences between a captured wire block and its rebuild, as
# {(step_or_trigger_type, dotted_path): reason}. List indices read as `[]`.
_REBUILD_ALLOWED_DIFFS: dict[tuple[str, str], str] = {}


def _diff_paths(a: object, b: object, path: str = "") -> set[str]:
    """Dotted paths where `a` and `b` differ; an absent key counts."""
    if isinstance(a, dict) and isinstance(b, dict):
        return {
            p
            for k in a.keys() | b.keys()
            for p in (
                _diff_paths(a[k], b[k], f"{path}.{k}" if path else k)
                if k in a and k in b
                else {f"{path}.{k}" if path else k}
            )
        }
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return {
            p for x, y in zip(a, b, strict=True) for p in _diff_paths(x, y, f"{path}[]")
        }
    return set() if a == b else {path}


class _WireFieldContext(_NoLookupContext):
    """A wire block's option values are already UUIDs, so a bare string a
    field-by-id lookup meets in one is a text value."""

    def field_by_id(self, object_ref, field_id):
        return {"id": field_id, "field_type": "text"}


def _rebuild(kind, block_type, wire, payload, target):
    """The builder call `normalize_step_patch` makes, with no other lookups."""
    import copy

    from kizen_builder.tools.automations import _payload_auto

    ctx = _WireFieldContext()
    if kind == "trigger":
        return _TRIGGER_BUILDERS[block_type](copy.deepcopy(wire), ctx)
    auto = _payload_auto(payload, target)
    return _STEP_BUILDERS[block_type](copy.deepcopy(wire), auto, ctx)


def test_blank_option_value_reads_and_rebuilds_unchanged():
    """Kizen saves a cleared option field as "" and reads it back bare."""
    from kizen_builder.translate import live_to_payload

    raw = load_fixture("automations/activity_logged_schedule_activity.raw.json")
    (step,) = [s for s in raw["steps"] if s["id"].startswith("bf8742aa")]
    step["action_change_field_value"]["actions"][0]["specific_field_value"] = ""
    payload = live_to_payload(raw)
    live = next(s for s in payload["steps"] if s["id"] == step["id"])
    block = live["action_change_field_value"]
    assert block["actions"][0]["specific_field_value"] == ""
    target = raw["custom_object"]["name"]
    rebuilt = _rebuild("step", "change_field_value", block, payload, target)
    assert rebuilt["actions"][0]["specific_field_value"] == ""


@pytest.mark.parametrize("kind, block_type, wire, payload, target", _WIRE_BLOCKS)
def test_builders_rebuild_wire_blocks_unchanged(
    kind, block_type, wire, payload, target
):
    """What `steps get` prints, re-applied through `steps edit`'s builder
    call, rebuilds value for value — so a copied block is a no-op."""
    allowed = {p for (t, p) in _REBUILD_ALLOWED_DIFFS if t == block_type}
    diffs = _diff_paths(wire, _rebuild(kind, block_type, wire, payload, target))
    unexpected = sorted(diffs - allowed)
    assert not unexpected, f"rebuild differs at {unexpected}"


def test_rebuild_allowed_diffs_all_occur():
    seen = {
        (p.values[1], d)
        for p in _WIRE_BLOCKS
        for d in _diff_paths(p.values[2], _rebuild(*p.values))
    }
    stale = sorted(set(_REBUILD_ALLOWED_DIFFS) - seen)
    assert not stale, f"_REBUILD_ALLOWED_DIFFS entries match no difference: {stale}"


# ---------------------------------------------------------------------------
# initialize_variable variable: data_type, is_array, unknown keys
# (confirmed live 2026-10-14: an unknown data_type is a bare HTTP 500)
# ---------------------------------------------------------------------------


def _variable_type_message() -> str:
    from typing import get_args

    from kizen_builder.models.spec.automations_shared import (
        AutomationVariableDataType,
    )

    *rest, last = (f"'{t}'" for t in get_args(AutomationVariableDataType))
    return f"Input should be {', '.join(rest)} or {last}"


def test_variable_data_type_matches_the_schema_snapshot():
    from typing import get_args

    from kizen_builder.models.spec.automations_shared import (
        AutomationVariableDataType,
    )
    from tests.drift.contracts import load_snapshot

    entry = load_snapshot()["contracts"]["schema:AutomationVariableRequest"]
    enum = entry["properties"]["data_type"]
    assert enum.startswith("ExecutionVariableDataTypeEnum{")
    assert set(get_args(AutomationVariableDataType)) == set(
        enum[enum.index("{") + 1 : -1].split(",")
    )


def _fixture_variable() -> dict:
    """An entity array variable as a live read carries it: all 11 keys."""
    raw = load_fixture("automations/condition_variable_rhs_pipeline.raw.json")
    return next(
        s["action_initialize_variable"]["variable"]
        for s in raw["steps"]
        if s["step_type"] == "initialize_variable"
        and "is_array_item_variable" in s["action_initialize_variable"]["variable"]
    )


def _edit_variable(variable: dict) -> dict:
    from kizen_builder.tools.automations import normalize_step_patch

    patch = {"action_initialize_variable": {"variable": variable, "sources": []}}
    payload = {
        **_LIVE_PAYLOAD,
        "steps": [{"key": "init", "type": "initialize_variable"}],
    }
    return normalize_step_patch(
        patch, "init", "initialize_variable", payload, "patients"
    )


_BAD_VARIABLES = [
    pytest.param({"name": "tags", "data_type": t}, "data_type", id=t)
    for t in ("text", "list", "object")
] + [
    pytest.param(
        {"name": "tags", "data_type": "string", "is_array": "maybe"},
        "is_array",
        id="is_array-maybe",
    ),
    pytest.param(
        {"name": "tags", "data_type": "string", "isArray": True},
        "isArray",
        id="isArray-typo",
    ),
]

_GOOD_VARIABLES = [
    pytest.param({"name": "owner", "data_type": "employee"}, id="employee"),
    pytest.param(
        {
            "name": "branch",
            "data_type": "entity",
            "data_subtype": "ceed733b-9dd9-4bf9-8c52-8ba1ac41da45",
        },
        id="entity",
    ),
    pytest.param({"name": "inbox", "data_type": "email"}, id="email"),
]


@pytest.mark.parametrize("path", ["create", "steps edit"])
@pytest.mark.parametrize("variable, field", _BAD_VARIABLES)
def test_bad_variable_is_a_spec_error(patch_live_lookups, path, variable, field):
    from pydantic import ValidationError

    spec = _one_step_spec("initialize_variable", {"variable": variable})
    with pytest.raises(ValidationError) as e:
        if path == "create":
            AutomationDef.model_validate(spec)
        else:
            _edit_variable(variable)
    (err,) = e.value.errors()
    assert err["loc"][-3:] == ("action_initialize_variable", "variable", field)
    if field == "data_type":
        assert err["msg"] == _variable_type_message()


@pytest.mark.parametrize("variable", [*_GOOD_VARIABLES, pytest.param(None, id="read")])
def test_good_variable_plans_on_both_paths(patch_live_lookups, variable):
    variable = variable or _fixture_variable()
    spec = _one_step_spec("initialize_variable", {"variable": dict(variable)})
    built = _build(spec)["steps"][0]["action_initialize_variable"]["variable"]
    edited = _edit_variable(dict(variable))["action_initialize_variable"]["variable"]
    assert built["data_type"] == edited["data_type"] == variable["data_type"]


# ---------------------------------------------------------------------------
# update_variable value_resolution (confirmed live 2026-10-14)
# ---------------------------------------------------------------------------


def _array_update_block(**extra: object) -> dict:
    return {
        "variable": {"name": "tags", "data_type": "string"},
        "sources": [
            {
                "source_type": "static",
                "source_subtype": "string",
                "value": ["b"],
                "array_separator": "comma",
            }
        ],
        "array_aggregation_mode": "add_all",
        "deduplicate_array": False,
        **extra,
    }


@pytest.mark.parametrize("value", ["add_only", "overwrite", "overwrite_except_null"])
def test_update_variable_forwards_value_resolution(patch_live_lookups, value):
    spec = _one_step_spec(
        "update_variable", _array_update_block(value_resolution=value)
    )
    block = _build(spec)["steps"][0]["action_update_variable"]
    assert block["value_resolution"] == value
    assert block["array_aggregation_mode"] == "add_all"
    assert block["deduplicate_array"] is False


@pytest.mark.parametrize("extra", [{}, {"value_resolution": None}])
def test_update_variable_omits_null_value_resolution(patch_live_lookups, extra):
    spec = _one_step_spec("update_variable", _array_update_block(**extra))
    assert "value_resolution" not in _build(spec)["steps"][0]["action_update_variable"]


@pytest.mark.parametrize(
    "key, value, allowed",
    [
        (
            "value_resolution",
            "append",
            "'add_only', 'overwrite' or 'overwrite_except_null'",
        ),
        ("array_aggregation_mode", "all", "'add_first_non_blank' or 'add_all'"),
    ],
)
def test_update_variable_rejects_unknown_option(key, value, allowed):
    spec = _one_step_spec("update_variable", _array_update_block(**{key: value}))
    with pytest.raises(ValueError, match=allowed):
        AutomationDef.model_validate(spec)


def test_initialize_variable_rejects_value_resolution(patch_live_lookups):
    block = _array_update_block(value_resolution="add_only")
    block["variable"]["is_array"] = True
    with pytest.raises(PlanError, match="only update_variable does"):
        _build(_one_step_spec("initialize_variable", block))


def test_live_update_variable_with_null_value_resolution_replans_unchanged(
    patch_live_lookups,
):
    """Post-2026-10-13 reads carry `value_resolution: null` on every
    update_variable. A spec copied from that read plans to the same wire
    block the translator produces, with no value_resolution key."""
    from kizen_builder.translate import live_to_payload

    raw = load_fixture("automations/update_variable_goto_branching.raw.json")
    step = next(s for s in raw["steps"] if s["step_type"] == "update_variable")
    step["action_update_variable"]["value_resolution"] = None
    live = next(s for s in live_to_payload(raw)["steps"] if s["id"] == step["id"])

    spec = _one_step_spec("update_variable", step["action_update_variable"])
    planned = _build(spec)["steps"][0]["action_update_variable"]
    assert "value_resolution" not in planned
    assert planned == live["action_update_variable"]


def _init_then_update_spec(
    *,
    is_array: bool | None,
    defined_as: str = "tags",
    value_resolution: str | None = "add_only",
) -> dict:
    variable: dict = {"name": defined_as, "data_type": "string"}
    if is_array is not None:
        variable["is_array"] = is_array
    spec = _one_step_spec("initialize_variable", {"variable": variable, "sources": []})
    spec["steps"][0]["key"] = "init"
    extra = {"value_resolution": value_resolution} if value_resolution else {}
    spec["steps"].append(
        {
            "key": "bump",
            "step_type": "update_variable",
            "order": 1,
            "parent_key": "init",
            "action_update_variable": _array_update_block(**extra),
        }
    )
    return spec


@pytest.mark.parametrize("is_array", [False, None])
def test_update_variable_rejects_value_resolution_on_scalar(
    patch_live_lookups, is_array
):
    with pytest.raises(PlanError, match="'bump' sets value_resolution on 'tags'"):
        _build(_init_then_update_spec(is_array=is_array))


def test_update_variable_value_resolution_on_array_plans(patch_live_lookups):
    steps = _build(_init_then_update_spec(is_array=True))["steps"]
    assert steps[1]["action_update_variable"]["value_resolution"] == "add_only"


def test_update_variable_value_resolution_on_undefined_variable_passes(
    patch_live_lookups,
):
    """No definition to check against: the server decides."""
    steps = _build(_init_then_update_spec(is_array=False, defined_as="other"))["steps"]
    assert steps[1]["action_update_variable"]["value_resolution"] == "add_only"


def _bump_block(spec: dict) -> dict:
    return _build(spec)["steps"][1]["action_update_variable"]


def test_new_array_update_defaults_to_add_only(patch_live_lookups):
    """The builder's default for a new step since 2026-11-10."""
    spec = _init_then_update_spec(is_array=True, value_resolution=None)
    assert _bump_block(spec)["value_resolution"] == "add_only"


@pytest.mark.parametrize("value", ["overwrite", "overwrite_except_null"])
def test_new_array_update_sends_the_value_given(patch_live_lookups, value):
    spec = _init_then_update_spec(is_array=True, value_resolution=value)
    assert _bump_block(spec)["value_resolution"] == value


@pytest.mark.parametrize(
    "is_array, defined_as",
    [(False, "tags"), (None, "tags"), (True, "other")],
    ids=["scalar", "is_array-unset", "undeclared"],
)
def test_new_update_of_a_non_array_gets_no_default(
    patch_live_lookups, is_array, defined_as
):
    spec = _init_then_update_spec(
        is_array=is_array, defined_as=defined_as, value_resolution=None
    )
    assert "value_resolution" not in _bump_block(spec)


def test_new_update_of_a_search_destination_defaults_to_add_only(patch_live_lookups):
    spec = _one_step_spec("update_variable", _array_update_block())
    spec["steps"][0].update(key="bump", order=1, parent_key="find")
    spec["steps"].insert(0, {**_search_into("tags"), "key": "find", "order": 0})
    assert _bump_block(spec)["value_resolution"] == "add_only"


def test_array_update_with_an_id_gets_no_default(patch_live_lookups):
    """An id means the step's settings come from elsewhere."""
    spec = _init_then_update_spec(is_array=True, value_resolution=None)
    spec["steps"][1]["id"] = "9a27c28b-c32a-43f6-ad80-56def1ded114"
    assert "value_resolution" not in _bump_block(spec)


def test_steps_add_array_update_defaults_to_add_only(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step

    step = {
        "step_type": "update_variable",
        "action_update_variable": {
            **_array_update_block(),
            "variable": {"name": "genders", "data_type": "string"},
        },
    }
    block = build_wire_step(step, _GENDERS_DECLARED, "patients")
    assert block["action_update_variable"]["value_resolution"] == "add_only"


def test_value_resolution_check_reads_raw_wire_steps():
    """``steps add`` can hand the check a live payload's raw step dicts."""
    from types import SimpleNamespace

    from kizen_builder.tools.planners.automations import (
        _scalar_value_resolution_problem,
    )

    def init(is_array):
        return {
            "step_type": "initialize_variable",
            "action_initialize_variable": {
                "variable": {
                    "name": "tags",
                    "data_type": "string",
                    "is_array": is_array,
                }
            },
        }

    block = {"variable": "tags", "value_resolution": "add_only"}
    scalar = SimpleNamespace(steps=[init(False), {"step_type": "delay"}])
    assert "isn't an array variable" in _scalar_value_resolution_problem(
        "bump", block, scalar
    )
    array = SimpleNamespace(steps=[init(True)])
    assert _scalar_value_resolution_problem("bump", block, array) is None


def test_translate_keeps_value_resolution_on_scalar_variable():
    from kizen_builder.translate import live_to_payload

    raw = load_fixture("automations/update_variable_goto_branching.raw.json")
    step = next(s for s in raw["steps"] if s["step_type"] == "update_variable")
    step["action_update_variable"]["value_resolution"] = "add_only"
    live = next(s for s in live_to_payload(raw)["steps"] if s["id"] == step["id"])
    assert live["action_update_variable"]["value_resolution"] == "add_only"


def _patient_field_id(api_name: str) -> str:
    patients = load_fixture("objects/patients.json")
    return next(f["id"] for f in patients["fields"] if f["api_name"] == api_name)


@pytest.mark.parametrize(
    "ref", ["mrn", "patients.mrn", "db489b3e-a880-41f7-90b9-312b8cfdd02b"]
)
def test_create_related_entity_context_entity_field_resolves(patch_live_lookups, ref):
    spec = _one_step_spec(
        "create_related_entity",
        {
            "target_object": "encounters",
            "new_entity_name": "Follow-up",
            "context_entity_field": ref,
        },
    )
    action = _build(spec)["steps"][0]["action_create_related_entity"]
    assert action["context_entity_field"] == _patient_field_id("mrn")


def _field_ref_trigger_spec(
    trigger_type: str, block: dict, *, goal: bool, target: str | None = "patients"
) -> dict:
    trigger = {"trigger_type": trigger_type, f"trigger_{trigger_type}": block}
    spec: dict = {
        "api_name": "field_ref_trigger_test",
        "name": "Field Ref Trigger Test",
        "type": "record_based" if target else "global",
        "target_object": target,
        "steps": [],
    }
    if goal:
        spec["steps"] = [
            {
                "key": "g0",
                "step_type": "goal",
                "order": 0,
                "parent_key": None,
                "step_goal": {"wait_type": "never", "triggers": [trigger]},
            }
        ]
    else:
        spec["triggers"] = [{**trigger, "order": 1}]
    return spec


def _field_ref_trigger_block(payload: dict, trigger_type: str, goal: bool) -> dict:
    if goal:
        (t,) = payload["steps"][0]["step_goal"]["triggers"]
    else:
        t = next(t for t in payload["triggers"] if t["type"] == trigger_type)
    return t[f"trigger_{trigger_type}"]


_FIELD_REF_TRIGGER_CASES = [
    ("field_updated", "mrn", {"fire_on_create": True}),
    ("on_or_around_date", "created", {"date_offset": "on_day_and_time"}),
]


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
@pytest.mark.parametrize("trigger_type, field, extra", _FIELD_REF_TRIGGER_CASES)
@pytest.mark.parametrize("qualified", [False, True], ids=["bare", "dotted"])
def test_trigger_field_ref_resolves(
    patch_live_lookups, trigger_type, field, extra, goal, qualified
):
    ref = f"patients.{field}" if qualified else field
    spec = _field_ref_trigger_spec(trigger_type, {"field_ref": ref, **extra}, goal=goal)
    block = _field_ref_trigger_block(_build(spec), trigger_type, goal)
    assert block["field_id"] == _patient_field_id(field)
    assert "field_ref" not in block


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
@pytest.mark.parametrize("trigger_type, field, extra", _FIELD_REF_TRIGGER_CASES)
def test_trigger_field_ref_uuid_passes_through(
    patch_live_lookups, trigger_type, field, extra, goal
):
    uuid = _patient_field_id(field)
    spec = _field_ref_trigger_spec(
        trigger_type, {"field_ref": uuid, **extra}, goal=goal
    )
    assert (
        _field_ref_trigger_block(_build(spec), trigger_type, goal)["field_id"] == uuid
    )


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
@pytest.mark.parametrize("trigger_type, field, extra", _FIELD_REF_TRIGGER_CASES)
def test_trigger_bare_field_ref_needs_a_target_object(
    patch_live_lookups, trigger_type, field, extra, goal
):
    spec = _field_ref_trigger_spec(
        trigger_type, {"field_ref": field, **extra}, goal=goal, target=None
    )
    with pytest.raises(PlanError, match="unqualified and the automation has no"):
        _build(spec)


def _variable_source_spec(field_ref: str) -> dict:
    source = {
        "source_type": "field_value",
        "source_subtype": "this_record_field",
        "field_ref": field_ref,
    }
    return {
        "name": "x",
        "api_name": "x",
        "type": "record_based",
        "target_object": "patients",
        "triggers": [{"trigger_type": "manual", "trigger_manual": {}}],
        "steps": [
            {
                "key": "val",
                "step_type": "initialize_variable",
                "order": 0,
                "action_initialize_variable": {
                    "sources": [source],
                    "variable": {"name": "val", "data_type": "string"},
                },
            }
        ],
    }


def _object_lookup_fails_with(monkeypatch, status: int) -> None:
    """Make the fixture lookup's LookupError for an unknown object an HTTP
    error, as the real lookup's `list_categories` call raises."""
    import kizen_builder.tools.planners.automations as ma
    from kizen_builder.api.client import KizenAPIError

    fixture_lookup = ma.get_object

    def get_object(api_name):
        try:
            return fixture_lookup(api_name)
        except LookupError:
            raise KizenAPIError(
                status, "No CustomObject matches the given query."
            ) from None

    monkeypatch.setattr(ma, "get_object", get_object)


@pytest.mark.parametrize("server_404", [False, True], ids=["lookup", "http_404"])
@pytest.mark.parametrize(
    "obj, problem",
    [
        (
            "custom_objects",
            "'custom_objects' is a merge-field namespace, not an object",
        ),
        ("entity_record", "'entity_record' is a merge-field namespace, not an object"),
        ("nope", "no object 'nope' in '[^']+'"),
    ],
    ids=["custom_objects", "entity_record", "unknown"],
)
def test_field_ref_on_an_unknown_object_names_the_step_and_ref(
    patch_live_lookups, monkeypatch, obj, problem, server_404
):
    """The real lookup 404s an unknown object ("No CustomObject matches the
    given query"), which used to surface bare, with no step or ref."""
    if server_404:
        _object_lookup_fails_with(monkeypatch, 404)
    with pytest.raises(PlanError) as e:
        _build(_variable_source_spec(f"{obj}.email"))
    assert re.fullmatch(
        f"step 'val': field '{obj}.email': {problem}. A field reference names "
        "the object by its api_name, e.g. 'client_client.email' for Contacts; "
        "kizen objects list shows them.",
        str(e.value),
    )


def test_object_lookup_server_error_is_not_an_unknown_object(
    patch_live_lookups, monkeypatch
):
    from kizen_builder.api.client import KizenAPIError

    _object_lookup_fails_with(monkeypatch, 500)
    with pytest.raises(KizenAPIError) as e:
        _build(_variable_source_spec("nope.email"))
    assert e.value.status_code == 500


def _notify_text_spec(content: str) -> dict:
    return {
        "api_name": "x",
        "name": "x",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "notify",
                "step_type": "notify_member_via_text",
                "order": 0,
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": content,
                },
            }
        ],
    }


@pytest.mark.parametrize("server_404", [False, True], ids=["lookup", "http_404"])
@pytest.mark.parametrize("token", ["nope.email", "nope.owner.email"])
def test_merge_field_on_an_unknown_object_fails_the_plan(
    patch_live_lookups, monkeypatch, token, server_404
):
    if server_404:
        _object_lookup_fails_with(monkeypatch, 404)
    with pytest.raises(PlanError) as e:
        _build(_notify_text_spec(f"Hi {{{{ {token} }}}}"))
    assert re.fullmatch(
        f"step 'notify': merge field '{{{{ {re.escape(token)} }}}}': no object "
        "'nope' in '[^']+'. A merge field starts with a merge-field namespace "
        "\\(entity_record, custom_objects, …\\) or an object's api_name; "
        "kizen objects list shows them.",
        str(e.value),
    )


def test_merge_field_unknown_field_on_a_real_object_falls_back(patch_live_lookups):
    payload = _build(_notify_text_spec("{{ patients.no_such_field }}"))
    html_content = payload["steps"][0]["action_notify_member_via_text"]["html_content"]
    assert 'data-merge-field-fallback-label="No Such Field"' in html_content
    assert 'data-merge-field-relationship="patients.no_such_field"' in html_content


def _contacts_text_steps_spec(new_name: str = "contact") -> dict:
    """A Contacts automation with a step of every type whose text takes merge
    fields, each naming the Contact's `created` field in its own form;
    ``new_name`` is the one in the new record's name."""
    by_record = "{{ contacts.created }}"
    source = {"source_type": "static", "source_subtype": "string", "value": by_record}
    on_a_file = {
        "model_name": "kizen/pro",
        "prompt": by_record,
        "input_value_source": {"type": "automation_variable", "variable": "note"},
    }
    blocks: list[tuple[str, dict]] = [
        (
            "initialize_variable",
            {
                "action_initialize_variable": {
                    "variable": {"name": "note", "data_type": "string"},
                    "sources": [source],
                }
            },
        ),
        (
            "update_variable",
            {
                "action_update_variable": {
                    "variable": {"name": "note", "data_type": "string"},
                    "sources": [source],
                }
            },
        ),
        (
            "call_llm",
            {"action_call_llm": {"model_name": "kizen/pro", "prompt": by_record}},
        ),
        ("file_content_extraction", {"action_file_content_extraction": on_a_file}),
        ("audio_transcription", {"action_audio_transcription": on_a_file}),
        (
            "schedule_activity",
            {
                "action_schedule_activity": {
                    "activity_type_id": "1cf296ff-d456-413b-80bd-dda8576ead55",
                    "schedule": {"type": "immediately"},
                    "assigned_to": {"assignment_type": "owner"},
                    "note": by_record,
                }
            },
        ),
        (
            "notify_member_via_text",
            {
                "action_notify_member_via_text": {
                    "team_member": {"type": "owner"},
                    "content": "{{ contact.created }}",
                }
            },
        ),
        (
            "create_related_entity",
            {
                "action_create_related_entity": {
                    "target_custom_object": "patients",
                    "new_entity_name": f"{{{{ {new_name}.created }}}}",
                }
            },
        ),
        (
            "condition",
            {
                "step_condition": {
                    "type": "llm_decision",
                    "llm_decision": {"model_name": "kizen/pro", "prompt": by_record},
                }
            },
        ),
    ]
    return {
        "api_name": "text_steps",
        "name": "Text steps",
        "type": "record_based",
        "target_object": "client_client",
        "steps": [
            {
                "key": step_type,
                "step_type": step_type,
                "order": i,
                "parent_key": blocks[i - 1][0] if i else None,
                **block,
            }
            for i, (step_type, block) in enumerate(blocks)
        ],
    }


def _html_sides(steps: list[dict]) -> dict[str, str]:
    from kizen_builder.tools.automation_check import _dig

    return {
        site.step_type: html
        for site in merge_fields.TEXT_SITES
        for step in steps
        if step["key"] == site.step_type
        for _, html in _dig(step, site.html)
    }


def _contact_span(namespace: str) -> str:
    # "Date Created" is the live label; the title-cased fallback is "Created".
    return (
        '<p><span class="kzn-merge-field" '
        'data-merge-field-fallback-label="Date Created" '
        f'data-merge-field-relationship="{namespace}.created">'
        f"{{{{ {namespace}.created }}}}</span></p>"
    )


@pytest.mark.parametrize("new_name", ["contact", "entity_record"])
def test_contacts_merge_fields_plan_cleanly_with_the_contact_fields_label(
    patch_live_lookups, new_name
):
    from kizen_builder.tools.automation_check import check_automation

    spec = _contacts_text_steps_spec(new_name)
    check_automation(spec)
    html = _html_sides(_build(spec)["steps"])
    form = {"notify_member_via_text": "contact", "create_related_entity": new_name}
    assert html == {
        s.step_type: _contact_span(form.get(s.step_type, "contacts"))
        for s in merge_fields.TEXT_SITES
    }


def test_a_contacts_automation_sent_back_as_exported_still_passes(patch_live_lookups):
    """The text a live read carries, its HTML side with the builder's spans
    included, goes back unchanged: as a new automation and as an update."""
    from kizen_builder.tools.automation_check import (
        check_automation,
        refuse_new_merge_fields,
    )

    spec = _contacts_text_steps_spec()
    live = _build(spec)["steps"]
    exported = copy.deepcopy(spec)
    for step, built in zip(exported["steps"], live, strict=True):
        for site in merge_fields.TEXT_SITES:
            if site.step_type != step["step_type"]:
                continue
            block, leaf = site.html.split(".")[0], site.html.split(".")[-1]
            source, target = built[block], step[block]
            if "sources[]" in site.html:
                source, target = source["sources"][0], target["sources"][0]
            elif "llm_decision" in site.html:
                source, target = source["llm_decision"], target["llm_decision"]
            target[leaf] = source[leaf]
    assert _html_sides(exported["steps"]) == _html_sides(live)

    check_automation(exported)
    assert _html_sides(_build(exported)["steps"]) == _html_sides(live)

    for i, step in enumerate(exported["steps"]):
        step["id"] = live[i]["id"] = f"id-{i}"
    checked = check_automation(exported)
    warnings = refuse_new_merge_fields(exported, live, checked.warnings)
    concepts = "kizen automations step-types concepts"
    assert [w for w in warnings if w.hint == concepts] == []


@pytest.mark.parametrize(
    "top", [{}, {"type": "global", "target_object": None}], ids=["object", "global"]
)
def test_contacts_is_no_namespace_off_a_contacts_automation(patch_live_lookups, top):
    """Kizen checks the field against Contacts but reads it off the trigger
    record, and refuses it on a global automation, so the plan refuses it."""
    spec = {**_notify_text_spec("Hi {{ contacts.email }}"), **top}
    if top:
        spec["steps"][0]["action_notify_member_via_text"]["team_member"] = {
            "type": "employee",
            "employee_id": "1cf296ff-d456-413b-80bd-dda8576ead55",
        }
    with pytest.raises(PlanError, match="no object 'contacts'"):
        _build(spec)


def test_an_object_named_contacts_is_read_only_off_contacts(
    patch_live_lookups, monkeypatch
):
    """Kizen reserves the name, but an object made before it did could carry
    it. On Contacts the token still means the Contact."""
    import kizen_builder.tools.planners.automations as ma

    patients = {**load_fixture("objects/patients.json"), "display_name": "Old Contacts"}

    def get_object(api_name):
        return patients if api_name == "contacts" else patch_live_lookups(api_name)

    monkeypatch.setattr(ma, "get_object", get_object)
    monkeypatch.setattr(
        ma.LiveContext,
        "_fields_with_options",
        lambda self, object_ref: get_object(object_ref)["fields"],
    )
    on_contacts = _build(_contacts_text_steps_spec())
    assert _html_sides(on_contacts["steps"])["call_llm"] == _contact_span("contacts")

    elsewhere = _build(_notify_text_spec("{{ contacts.mrn }}"))
    html = elsewhere["steps"][0]["action_notify_member_via_text"]["html_content"]
    assert 'data-merge-field-objectname="Old Contacts"' in html


@pytest.mark.parametrize(
    ("live_prompt", "refused"),
    [("{{ contacts.created }}", True), ("{{ custom_objects.created }}", False)],
    ids=["update-adds-it", "already-live"],
)
def test_update_on_contacts_refuses_only_a_wrong_form_it_brings_in(
    live_mcp_automation, live_prompt, refused
):
    raw = live_mcp_automation
    raw["custom_object"]["name"] = "client_client"
    first = min(raw["steps"], key=lambda s: s["order"])
    first["action_call_llm"]["prompt"] = live_prompt
    wrong = "{{ custom_objects.created }}"
    spec = _update_spec(raw, {"prompt": f"Since {wrong}?"}, {})
    spec["target_object"] = "client_client"
    if refused:
        with pytest.raises(SpecProblems) as e:
            plan_update_automation(spec)
        assert [(f.got, f.suggestion) for f in e.value.errors] == [
            (wrong, "{{ contacts.created }}")
        ]
    else:
        (op,) = plan_update_automation(spec).operations
        assert wrong in json.dumps(op.preview["warnings"])


def _field_updated_values(block: dict, *, goal: bool = False) -> dict:
    spec = _field_ref_trigger_spec(
        "field_updated",
        {"fire_on_create": False, **block},
        goal=goal,
        target="encounters",
    )
    return _field_ref_trigger_block(_build(spec), "field_updated", goal)


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
def test_field_updated_option_label_resolves(patch_live_lookups, goal):
    block = _field_updated_values(
        {
            "field_ref": "encounter_priority",
            "from_match_mode": "specific_value",
            "from_value": "routine",
            "to_match_mode": "specific_value",
            "to_value": "Urgent",
        },
        goal=goal,
    )
    assert block["to_value"] == _option_id("encounters", "encounter_priority", "Urgent")
    assert block["from_value"] == _option_id(
        "encounters", "encounter_priority", "Routine"
    )


def test_field_updated_checkbox_labels_resolve(patch_live_lookups):
    wheelchair = _option_id("encounters", "special_arrangements", "Wheelchair")
    block = _field_updated_values(
        {"field_ref": "special_arrangements", "to_value": ["Wheelchair"]}
    )
    assert block["to_value"] == [wheelchair]


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
def test_field_updated_unknown_option_lists_the_options(patch_live_lookups, goal):
    with pytest.raises(PlanError) as e:
        _field_updated_values(
            {"field_ref": "special_arrangements", "to_value": "Cane"}, goal=goal
        )
    assert str(e.value).endswith(
        "'Cane' isn't an option of 'special_arrangements' on 'encounters'. "
        "Options: Wheelchair, Walker / Crutches, Interpreter, Oxygen, Other"
    )
    where = (
        "step 'g0': goal trigger 'goal_trigger_0'"
        if goal
        else "trigger 'trigger.field_updated.1'"
    )
    assert str(e.value).startswith(where)


def test_field_updated_ids_and_reads_need_no_lookup(patch_live_lookups):
    urgent = _option_id("encounters", "encounter_priority", "Urgent")
    read = {"id": urgent, "name": "Urgent", "deleted": False}
    block = _field_updated_values(
        {"field_ref": "encounter_priority", "from_value": urgent, "to_value": read}
    )
    assert block["from_value"] == block["to_value"] == urgent


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
def test_field_updated_value_without_a_mode_plans_specific_value(
    patch_live_lookups, goal
):
    """Kizen stores any_including_blank for a mode left out, which fired the
    trigger on every change."""
    block = _field_updated_values(
        {
            "field_ref": "encounter_priority",
            "from_value": "Routine",
            "to_value": "Urgent",
        },
        goal=goal,
    )
    assert block["from_match_mode"] == block["to_match_mode"] == "specific_value"


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
def test_field_updated_date_range_without_a_mode_plans_date_between(
    patch_live_lookups, goal
):
    """The UI stores date_between for a date range; Kizen accepts
    specific_value for one too (probed 2026-11-17)."""
    date_range = {
        "date_start": "2026-07-05T06:15:00.000Z",
        "date_end": "2026-07-19T04:00:00.000Z",
        "type": "date_range",
    }
    block = _field_updated_values(
        {"field_ref": "encounter_start", "to_value": date_range}, goal=goal
    )
    assert block["to_match_mode"] == "date_between"
    assert block["to_value"] == date_range


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
def test_field_updated_explicit_mode_wins_and_no_value_gets_no_mode(
    patch_live_lookups, goal
):
    block = _field_updated_values(
        {
            "field_ref": "encounter_priority",
            "from_match_mode": "any_excluding_blank",
            "from_value": "Routine",
            "to_match_mode": "any_including_blank",
            "to_value": "Urgent",
        },
        goal=goal,
    )
    assert block["from_match_mode"] == "any_excluding_blank"
    assert block["to_match_mode"] == "any_including_blank"
    bare = _field_updated_values({"field_ref": "encounter_priority"}, goal=goal)
    assert "from_match_mode" not in bare and "to_match_mode" not in bare


@pytest.mark.parametrize("goal", [False, True], ids=["trigger", "goal"])
def test_the_preview_names_a_planned_match_mode(patch_live_lookups, goal):
    spec = _field_ref_trigger_spec(
        "field_updated",
        {
            "field_ref": "encounter_priority",
            "fire_on_create": False,
            "to_value": "Urgent",
        },
        goal=goal,
        target="encounters",
    )
    (op,) = plan_create_automation(spec).operations
    where = (
        "step 'g0' goal trigger 'goal_trigger_0'"
        if goal
        else "trigger 'trigger.field_updated.1'"
    )
    assert op.preview["defaults"] == [
        f"{where} to_match_mode: 'specific_value' (to_value is set)"
    ]


_FU_TRIGGER_ID = "3f0f2a8e-6f5e-4d55-9a57-0c3c3e1f8b01"
_FU_GOAL_ID = "8d1c7a52-2b8e-4f0e-a3f4-6b1f5d0c9e02"
_FU_GOAL_TRIGGER_ID = "c4b6e0d9-7a3f-4e21-8f5b-2d9a1c7e4f03"


def _field_updated_update(live_value: bool) -> tuple[dict, dict]:
    """A live encounters automation whose trigger and goal trigger store
    any_including_blank, with a to_value of Urgent or none, and an update
    spec of it that sets to_value Urgent and leaves the modes out."""
    urgent = _option_id("encounters", "encounter_priority", "Urgent")
    live_block = {
        "from_match_mode": "any_including_blank",
        "to_match_mode": "any_including_blank",
        "from_value": None,
        "to_value": {"id": urgent} if live_value else None,
    }
    goal = {
        "id": _FU_GOAL_ID,
        "step_type": "goal",
        "order": 0,
        "description": "Goal",
        "user_description": "",
        "parent_step_id": None,
        "parent_condition": "",
        "action_on_failure": "silent_continue",
        "should_skip_execution": False,
        "error_notification_severity_level": "inherit",
        "step_goal": {
            "wait_type": "never",
            "triggers": [
                {
                    "id": _FU_GOAL_TRIGGER_ID,
                    "trigger_type": "field_updated",
                    "trigger_field_updated": live_block,
                }
            ],
        },
    }
    raw = {
        "id": "5e7d9b1a-0c2f-4a8e-b6d3-1f4e7a9c2b04",
        "api_name": "priority_urgent",
        "name": "Priority Urgent",
        "revision": 3,
        "active": False,
        "triggers": [
            {
                "id": _FU_TRIGGER_ID,
                "trigger_type": "field_updated",
                "trigger_field_updated": dict(live_block),
            }
        ],
        "steps": [goal],
    }
    spec_block = {
        "field_ref": "encounter_priority",
        "fire_on_create": False,
        "to_value": "Urgent",
    }
    spec = {
        "api_name": raw["api_name"],
        "name": raw["name"],
        "type": "record_based",
        "target_object": "encounters",
        "triggers": [
            {
                "trigger_type": "field_updated",
                "id": _FU_TRIGGER_ID,
                "order": 1,
                "trigger_field_updated": spec_block,
            }
        ],
        "steps": [
            {
                "key": "g0",
                "id": _FU_GOAL_ID,
                "step_type": "goal",
                "order": 0,
                "parent_key": None,
                "step_goal": {
                    "wait_type": "never",
                    "triggers": [
                        {
                            "id": _FU_GOAL_TRIGGER_ID,
                            "trigger_type": "field_updated",
                            "trigger_field_updated": spec_block,
                        }
                    ],
                },
                **_live_step_keys(goal),
            }
        ],
    }
    return raw, spec


@pytest.mark.parametrize(
    "live_value, planned",
    [(True, "any_including_blank"), (False, "specific_value")],
    ids=["live_value_keeps_mode", "value_added_gets_default"],
)
def test_update_omitting_a_match_mode_keeps_the_live_one(
    patch_live_lookups, monkeypatch, live_value, planned
):
    """Kizen stores a mode for a side with no value, so a live mode is kept
    only beside a live value: adding to_value to an any-change trigger must
    not keep any_including_blank."""
    import kizen_builder.tools.planners.automations as ma

    raw, spec = _field_updated_update(live_value)
    listing = [{"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    (op,) = plan_update_automation(spec).operations
    trigger = op.payload["triggers"][1]
    (goal_trigger,) = op.payload["steps"][0]["step_goal"]["triggers"]
    assert trigger["trigger_field_updated"]["to_match_mode"] == planned
    assert goal_trigger["trigger_field_updated"]["to_match_mode"] == planned
    named = {trigger["key"], "g0"}
    if live_value:
        assert named <= set(op.preview["keeps_live"])
        assert "defaults" not in op.preview
    else:
        assert not named & set(op.preview.get("keeps_live", []))
        assert op.preview["defaults"] == [
            f"trigger '{trigger['key']}' to_match_mode: 'specific_value' (to_value is set)",
            "step 'g0' goal trigger 'goal_trigger_0' to_match_mode: 'specific_value' "
            "(to_value is set)",
        ]


def test_update_keeps_a_goal_match_mode_without_the_trigger_id(
    patch_live_lookups, monkeypatch
):
    import kizen_builder.tools.planners.automations as ma

    raw, spec = _field_updated_update(live_value=True)
    del spec["steps"][0]["step_goal"]["triggers"][0]["id"]
    monkeypatch.setattr(ma, "list_automations", lambda: [raw])
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    (op,) = plan_update_automation(spec).operations
    (goal_trigger,) = op.payload["steps"][0]["step_goal"]["triggers"]
    assert goal_trigger["trigger_field_updated"]["to_match_mode"] == (
        "any_including_blank"
    )
    assert "g0" in op.preview["keeps_live"]


# ---------------------------------------------------------------------------
# A goal's Activity Logged trigger: scheduled_activity_variable
# ---------------------------------------------------------------------------

_SA_GOAL_ID = "0b6f3e2a-9c1d-4e8f-a7b5-3d2c1e0f9a11"
_SA_GOAL_TRIGGER_ID = "7e4d2c1b-8a9f-4b3e-9c6d-5f1a0e2b3c12"
_SA_VAR_ID = "c6a54c3a-485c-454e-9583-2eff6c4b837a"
_SA_INIT_ID = "4a2b8c6d-1e3f-4a5b-8c7d-9e0f1a2b3c13"


def _scheduled_goal_spec(**trigger_block) -> dict:
    """Declares `act_id` and waits in a goal for a Follow Up; the goal's
    activity_logged block gets `trigger_block`."""
    return {
        "api_name": "goal_probe",
        "name": "Goal Probe",
        "type": "record_based",
        "target_object": "patients",
        "steps": [
            {
                "key": "v",
                "order": 0,
                "parent_key": None,
                "step_type": "initialize_variable",
                "action_initialize_variable": {
                    "variable": {"name": "act_id", "data_type": "string"},
                    "sources": [],
                },
            },
            {
                "key": "g",
                "order": 1,
                "parent_key": "v",
                "step_type": "goal",
                "step_goal": {
                    "wait_type": "delay",
                    "delay_type": "days",
                    "delay_amount": 3,
                    "triggers": [
                        {
                            "trigger_type": "activity_logged",
                            "trigger_activity_logged": {
                                "activity_type": "follow_up",
                                **trigger_block,
                            },
                        }
                    ],
                },
            },
        ],
    }


def _goal_activity_block(payload: dict) -> dict:
    goal = next(s for s in payload["steps"] if s["type"] == "goal")
    (trigger,) = goal["step_goal"]["triggers"]
    return trigger["trigger_activity_logged"]


def test_goal_activity_logged_plans_its_scheduled_activity_variable(
    patch_live_lookups,
):
    payload = _build(
        _scheduled_goal_spec(scheduled_activity_variable={"name": "act_id"})
    )
    assert _goal_activity_block(payload) == {
        "activity_type_id": "a0000000-0000-4000-8000-0000000000c2",
        "scheduled_activity_variable": "act_id",
    }
    assert "scheduled_activity_variable" not in _goal_activity_block(
        _build(_scheduled_goal_spec())
    )


def test_automation_activity_logged_trigger_refuses_scheduled_activity_variable(
    patch_live_lookups,
):
    spec = _scheduled_goal_spec()
    spec["triggers"] = [
        {
            "trigger_type": "activity_logged",
            "order": 0,
            "trigger_activity_logged": {
                "activity_type": "follow_up",
                "scheduled_activity_variable": "act_id",
            },
        }
    ]
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == (
        "trigger 'trigger.activity_logged.1' trigger_activity_logged: "
        "scheduled_activity_variable works only on an Activity Logged trigger "
        "inside a goal step (step_goal.triggers); Kizen refuses it on an "
        "automation's trigger."
    )
    spec["triggers"][0]["trigger_activity_logged"]["scheduled_activity_variable"] = None
    trigger = _build(spec)["triggers"][-1]
    assert trigger["trigger_activity_logged"] == {
        "activity_type_id": "a0000000-0000-4000-8000-0000000000c2"
    }


def test_goal_trigger_key_the_planner_drops_is_refused(patch_live_lookups):
    with pytest.raises(PlanError) as e:
        _build(_scheduled_goal_spec(new_setting="on"))
    assert str(e.value).startswith(
        "step 'g' goal trigger 'goal_trigger_0' trigger_activity_logged: "
        "new_setting would be silently dropped"
    )


def _scheduled_goal_live(monkeypatch) -> dict:
    """`_scheduled_goal_spec` as a live automation whose goal trigger waits
    on `act_id`, served to `plan_update_automation`."""
    import kizen_builder.tools.planners.automations as ma

    variable = {
        "id": _SA_VAR_ID,
        "name": "act_id",
        "data_type": "string",
        "data_subtype": None,
        "deleted": False,
        "is_array": False,
        "is_return_variable": False,
    }
    envelope = {
        "description": "",
        "user_description": "",
        "parent_condition": "",
        "action_on_failure": "notify_continue",
        "should_skip_execution": False,
        "error_notification_severity_level": "inherit",
    }
    raw = {
        "id": "2d8f6a4c-3b1e-4c9d-8e7f-0a1b2c3d4e14",
        "api_name": "goal_probe",
        "name": "Goal Probe",
        "revision": 2,
        "active": False,
        "triggers": [],
        "variables": [variable],
        "steps": [
            {
                **envelope,
                "id": _SA_INIT_ID,
                "step_type": "initialize_variable",
                "order": 0,
                "parent_step_id": None,
                "action_initialize_variable": {"variable": variable, "sources": []},
            },
            {
                **envelope,
                "id": _SA_GOAL_ID,
                "step_type": "goal",
                "order": 1,
                "parent_step_id": _SA_INIT_ID,
                "step_goal": {
                    "wait_type": "delay",
                    "delay_type": "days",
                    "delay_amount": 3,
                    "triggers": [
                        {
                            "id": _SA_GOAL_TRIGGER_ID,
                            "trigger_type": "activity_logged",
                            "trigger_activity_logged": {
                                "activity_type": {
                                    "id": "a0000000-0000-4000-8000-0000000000c2",
                                    "name": "Follow Up",
                                },
                                "scheduled_activity_variable": variable,
                            },
                        }
                    ],
                },
            },
        ],
    }
    listing = [{"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _scheduled_goal_update(raw: dict, **trigger_block) -> dict:
    spec = _scheduled_goal_spec(**trigger_block)
    for step, live in zip(spec["steps"], raw["steps"], strict=True):
        step.update(id=live["id"], **_live_step_keys(live))
    spec["steps"][1]["step_goal"]["triggers"][0]["id"] = _SA_GOAL_TRIGGER_ID
    return spec


@pytest.mark.parametrize(
    "trigger_id",
    [_SA_GOAL_TRIGGER_ID, "9b1e3c55-0d2a-4f6e-8a7b-3c4d5e6f7a81", None],
    ids=["current_id", "stale_id", "no_id"],
)
def test_update_omitting_scheduled_activity_variable_keeps_the_live_one(
    patch_live_lookups, monkeypatch, trigger_id
):
    """A PUT without it clears it, and every PUT gives the goal's triggers
    new ids (both confirmed live 2026-11-25), so a trigger whose kind is the
    goal's only one pairs without its id."""
    spec = _scheduled_goal_update(_scheduled_goal_live(monkeypatch))
    spec["steps"][1]["step_goal"]["triggers"][0]["id"] = trigger_id
    payload, keeps_live = _planned(spec)
    assert _goal_activity_block(payload)["scheduled_activity_variable"] == "act_id"
    assert keeps_live == ["g"]


def test_update_explicit_null_clears_scheduled_activity_variable(
    patch_live_lookups, monkeypatch
):
    raw = _scheduled_goal_live(monkeypatch)
    payload, keeps_live = _planned(
        _scheduled_goal_update(raw, scheduled_activity_variable=None)
    )
    assert "scheduled_activity_variable" not in _goal_activity_block(payload)
    assert keeps_live == []


def test_update_does_not_pair_goal_triggers_of_one_kind_and_says_so(
    patch_live_lookups, monkeypatch
):
    raw = _scheduled_goal_live(monkeypatch)
    (live_trigger,) = raw["steps"][1]["step_goal"]["triggers"]
    raw["steps"][1]["step_goal"]["triggers"].append(
        {
            **live_trigger,
            "id": "9b1e3c55-0d2a-4f6e-8a7b-3c4d5e6f7a82",
            "trigger_activity_logged": {
                **live_trigger["trigger_activity_logged"],
                "scheduled_activity_variable": None,
            },
        }
    )
    spec = _scheduled_goal_update(raw)
    (spec_trigger,) = spec["steps"][1]["step_goal"]["triggers"]
    del spec_trigger["id"]
    spec["steps"][1]["step_goal"]["triggers"].append(dict(spec_trigger))
    (op,) = plan_update_automation(spec).operations
    goal = op.payload["steps"][1]["step_goal"]
    assert not any(
        "scheduled_activity_variable" in t["trigger_activity_logged"]
        for t in goal["triggers"]
    )
    assert "keeps_live" not in op.preview
    assert op.preview["warnings"] == [
        f"step 'g' goal trigger '{key}' (activity_logged) matches no live "
        "trigger by id, and its kind isn't unique in the goal, so its live "
        "settings aren't kept. Give it the live trigger's current id "
        "(`automations show`), or set them in the spec."
        for key in ("goal_trigger_0", "goal_trigger_1")
    ]


def test_patterns_doc_scheduled_activity_goal_plans(patch_live_lookups):
    """The steps of "Waiting for the activity it scheduled" in
    `kizen docs show automation-patterns`."""
    doc = FIXTURES.parents[1] / "src/kizen_builder/docs/specs/automation-patterns.md"
    text = doc.read_text()
    section = text.split("### Waiting for the activity it scheduled", 1)[1]
    steps = json.loads(section.split("```json", 1)[1].split("```", 1)[0])
    payload = _build(
        {
            "api_name": "pattern",
            "name": "Pattern",
            "type": "record_based",
            "target_object": "patients",
            "steps": steps,
        }
    )
    schedule = next(s for s in payload["steps"] if s["type"] == "schedule_activity")
    assert schedule["action_schedule_activity"]["target_variable"] == "follow_up_id"
    assert _goal_activity_block(payload)["scheduled_activity_variable"] == (
        "follow_up_id"
    )


@pytest.mark.parametrize(
    "ref",
    [
        "encounters",
        "patients.encounters",
        {"id": "b69f1a9c-3f3b-4c4d-9989-60a83373c0e8"},
    ],
)
def test_start_automation_relationship_field_ids_resolve(patch_live_lookups, ref):
    spec = _one_step_spec(
        "start_automation",
        {
            "record_source": "related_record",
            "relationship_field_ids": [ref],
            "automation_ids": ["00000000-0000-4000-8000-000000000001"],
        },
    )
    action = _build(spec)["steps"][0]["action_start_automation"]
    assert action["relationship_field_ids"] == [_patient_field_id("encounters")]


def test_stop_execution_maps_to_its_config_block():
    from kizen_builder.models.spec.automations import _STEP_TYPE_TO_CONFIG_FIELD

    assert _STEP_TYPE_TO_CONFIG_FIELD["stop_execution"] == "action_stop_execution"
    spec = _one_step_spec("stop_execution", {})
    del spec["steps"][0]["action_stop_execution"]
    AutomationDef.model_validate(spec)


@pytest.mark.parametrize("step_type", ["branch", "merge_branches", "next_or_finish"])
def test_configless_step_with_stop_execution_block_rejected(step_type):
    spec = _merged_condition_spec()
    merge = next(s for s in spec["steps"] if s["step_type"] == "merge_branches")
    merge.update(
        step_type=step_type, action_stop_execution={"action": "stop_and_complete"}
    )
    with pytest.raises(ValueError, match=f"'{step_type}' takes no config block"):
        AutomationDef.model_validate(spec)


# ---------------------------------------------------------------------------
# assign_team_member — each `type` needs its own keys. The server 400s a
# selector without them, but its message for a wrong hop names the wrong field.
# ---------------------------------------------------------------------------

_EMPLOYEE = "33333333-3333-3333-3333-333333333333"
_HOP = "889f65e2-dd31-42f0-a088-c3c1dd8ea484"  # encounters.patient_rel, many_to_one
_FAR_SELECTOR = "35b02ad4-0d62-4cfb-90d4-dbe4b9dc5904"  # patients.owner


def _assign_spec(block: dict, target_object: str | None = "encounters") -> dict:
    return {
        "api_name": "assign_test",
        "name": "Assign Test",
        "type": "record_based" if target_object else "global",
        "target_object": target_object,
        "steps": [
            {
                "key": "assign",
                "step_type": "assign_team_member",
                "order": 0,
                "parent_key": None,
                "action_assign_team_member": block,
            }
        ],
    }


@pytest.mark.parametrize(
    ("block", "missing"),
    [
        ({"type": "team_member"}, "employee_id: a team member's UUID"),
        ({"type": "round_robin_role"}, "role_id: a role's UUID"),
        ({"type": "round_robin_team_members"}, "employee_ids: team member UUIDs"),
        (
            {"type": "team_selector_field"},
            "field_id: a team-selector field on the automation's own object",
        ),
        (
            {"type": "related_team_selector_field", "field_id": _FAR_SELECTOR},
            "related_field_id: a single-value relationship field on the "
            "automation's own object",
        ),
        (
            {"type": "related_team_selector_field", "related_field_id": _HOP},
            "field_id: a team-selector field on the object related_field_id points to",
        ),
    ],
)
def test_assign_team_member_missing_key_rejected(patch_live_lookups, block, missing):
    with pytest.raises(PlanError) as e:
        _build(_assign_spec(block))
    msg = str(e.value)
    assert f"'assign' (type {block['type']}) needs {missing}." in msg
    assert "not that a run assigns anyone" in msg


def test_assign_team_member_round_robin_all_needs_nothing(patch_live_lookups):
    block = _build(_assign_spec({"type": "round_robin_all"}))["steps"][0]
    assert block["action_assign_team_member"] == {"type": "round_robin_all"}


def test_assign_team_member_read_dialect_satisfies_the_check(patch_live_lookups):
    block = {
        "type": "related_team_selector_field",
        "related_field": {"id": _HOP, "name": "patient_rel"},
        "field": {"id": _FAR_SELECTOR, "name": "owner"},
    }
    built = _build(_assign_spec(block))["steps"][0]["action_assign_team_member"]
    assert built == {
        "type": "related_team_selector_field",
        "field_id": _FAR_SELECTOR,
        "related_field_id": _HOP,
    }
    employee = {"type": "team_member", "employee": {"id": _EMPLOYEE}}
    built = _build(_assign_spec(employee))["steps"][0]["action_assign_team_member"]
    assert built == {"type": "team_member", "employee_id": _EMPLOYEE}


def test_assign_team_member_related_selector_builds_both_keys(patch_live_lookups):
    block = {
        "type": "related_team_selector_field",
        "related_field_id": _HOP,
        "field_id": _FAR_SELECTOR,
    }
    built = _build(_assign_spec(block))["steps"][0]["action_assign_team_member"]
    assert built == {
        "type": "related_team_selector_field",
        "related_field_id": _HOP,
        "field_id": _FAR_SELECTOR,
    }


def test_assign_team_member_hop_must_be_single_value(patch_live_lookups):
    block = {
        "type": "related_team_selector_field",
        "related_field_id": "ae78e103-ab10-47d5-9dbc-730c26ae4882",  # many_to_many
        "field_id": _FAR_SELECTOR,
    }
    with pytest.raises(PlanError) as e:
        _build(_assign_spec(block))
    assert str(e.value) == (
        "assign_team_member step 'assign': related_field_id is 'conditions' on "
        "'encounters', which isn't a single-value relationship field "
        "(field_type relationship, cardinality many_to_many). It must be the hop "
        "from this object; field_id names the selector on the far object."
    )


def test_assign_team_member_hop_must_be_on_target_object(patch_live_lookups):
    # The reported shape: the far object's selector passed as the hop.
    block = {
        "type": "related_team_selector_field",
        "related_field_id": _FAR_SELECTOR,
        "field_id": _FAR_SELECTOR,
    }
    with pytest.raises(PlanError) as e:
        _build(_assign_spec(block))
    assert str(e.value) == (
        f"assign_team_member step 'assign': related_field_id {_FAR_SELECTOR} "
        "isn't a field on 'encounters'. It must be the hop from this object; "
        "field_id names the selector on the far object."
    )


def test_assign_team_member_hop_check_skipped_without_an_object():
    class Unreadable:
        def object_data(self, api_name):
            raise PlanError(f"object '{api_name}' not found")

    block = {
        "type": "related_team_selector_field",
        "related_field_id": _FAR_SELECTOR,
        "field_id": _FAR_SELECTOR,
    }
    for target_object in ("encounters", None):
        auto = AutomationDef.model_validate(_assign_spec(block, target_object))
        assert _assign_team_member_problem("assign", block, auto, Unreadable()) is None


def test_steps_add_and_edit_check_assign_team_member(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step, normalize_step_patch

    block = {"type": "team_selector_field"}
    step = {
        "key": "assign",
        "step_type": "assign_team_member",
        "action_assign_team_member": block,
    }
    with pytest.raises(
        PlanError, match="'assign' \\(type team_selector_field\\) needs"
    ):
        build_wire_step(step, _LIVE_PAYLOAD, "encounters")
    patch = {"action_assign_team_member": dict(block)}
    with pytest.raises(
        PlanError, match="'assign' \\(type team_selector_field\\) needs"
    ):
        normalize_step_patch(
            patch, "assign", "assign_team_member", _LIVE_PAYLOAD, "encounters"
        )


def test_notify_team_member_selector_not_checked(patch_live_lookups):
    """`_team_member_selector` is shared; the assign check stays on assign."""
    spec = _assign_spec({"type": "round_robin_all"})
    spec["steps"][0] = {
        "key": "notify",
        "step_type": "notify_member_via_text",
        "order": 0,
        "parent_key": None,
        "action_notify_member_via_text": {
            "team_member": {"type": "employee"},
            "content": "hi",
        },
    }
    action = _build(spec)["steps"][0]["action_notify_member_via_text"]
    assert action["team_member"] == {"type": "employee"}


_BY_OWNER = {"type": "team_selector_field", "field_ref": "owner"}
_MESSAGE_ID = "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize("key", ["team_member", "cc_team_member"])
def test_notify_email_sends_one_employee_as_employees(patch_live_lookups, key):
    """Kizen refuses `employee` on an email step (confirmed live
    2026-11-16), the text step's spelling for one team member."""
    block = {"team_member": {"type": "owner"}, "id": _MESSAGE_ID}
    block[key] = {"type": "employee", "employee_id": "e-1"}
    wire = _build(_one_step_spec("notify_member_via_email", block))["steps"][0][
        "action_notify_member_via_email"
    ]
    assert wire[key] == {"type": "employees", "employee_ids": ["e-1"]}


@pytest.mark.parametrize(
    ("step_type", "block", "selector"),
    [
        ("assign_team_member", _BY_OWNER, None),
        (
            "notify_member_via_email",
            {"team_member": _BY_OWNER, "email_template_id": _MESSAGE_ID},
            "team_member",
        ),
        (
            "notify_member_via_email",
            {
                "team_member": {"type": "owner"},
                "cc_team_member": _BY_OWNER,
                "email_template_id": _MESSAGE_ID,
            },
            "cc_team_member",
        ),
        (
            "notify_member_via_text",
            {"team_member": _BY_OWNER, "content": "hi"},
            "team_member",
        ),
        (
            "send_related_contact_email",
            {
                "send_to_contact_field": _MESSAGE_ID,
                "email": _MESSAGE_ID,
                "cc_team_member": _BY_OWNER,
            },
            "cc_team_member",
        ),
    ],
)
def test_team_member_selector_resolves_field_ref(
    patch_live_lookups, step_type, block, selector
):
    """Each `_team_member_selector` caller sends `field_ref` as `field_id`."""
    action = _build(_one_step_spec(step_type, block))["steps"][0][
        _block_field_for(step_type)
    ]
    built = action[selector] if selector else action
    assert built == {"type": "team_selector_field", "field_id": _FAR_SELECTOR}


def test_team_member_selector_field_id_wins_over_field_ref(patch_live_lookups):
    block = {**_BY_OWNER, "field_id": _EMPLOYEE}
    action = _build(_one_step_spec("assign_team_member", block))["steps"][0][
        "action_assign_team_member"
    ]
    assert action == {"type": "team_selector_field", "field_id": _EMPLOYEE}


def test_translate_keeps_an_incomplete_assign_team_member():
    """Live reads skip the check, so an existing automation still roundtrips."""
    from kizen_builder.translate import live_to_payload

    raw = load_fixture("automations/kitchen_sink_triggers.raw.json")
    step = next(s for s in raw["steps"] if s["step_type"] == "assign_team_member")
    step["action_assign_team_member"] = {"type": "team_selector_field", "field": None}
    live = next(s for s in live_to_payload(raw)["steps"] if s["id"] == step["id"])
    assert live["action_assign_team_member"] == {"type": "team_selector_field"}


def test_steps_edit_checks_value_resolution_on_a_scalar_variable(patch_live_lookups):
    """`steps edit` shares the spec path's built-block checks."""
    from kizen_builder.tools.automations import normalize_step_patch

    payload = {
        **_GENDERS_DECLARED,
        "steps": [
            {
                **_GENDERS_DECLARED["steps"][0],
                "action_initialize_variable": {
                    "sources": [],
                    "variable": {"name": "genders", "data_type": "string"},
                },
            }
        ],
    }
    patch = {
        "action_update_variable": {
            "variable": "genders",
            "value_resolution": "add_only",
        }
    }
    with pytest.raises(PlanError, match="isn't an array variable"):
        normalize_step_patch(patch, "bump", "update_variable", payload, "patients")


def _edit_return_variable(live: bool, patched: dict) -> object:
    """`steps edit` on a variable whose live `is_return_variable` is `live`,
    with `patched` merged into the variable `steps get` would print."""
    from kizen_builder.tools.automations import normalize_step_patch

    variable = {"name": "genders", "data_type": "string", "is_array": True}
    step = _GENDERS_DECLARED["steps"][0]
    payload = {
        **_GENDERS_DECLARED,
        "steps": [
            {
                **step,
                "action_initialize_variable": {
                    "sources": [],
                    "variable": {**variable, "is_return_variable": live},
                },
            }
        ],
    }
    patch = {
        "action_initialize_variable": {
            "sources": [],
            "variable": {**variable, **patched},
            "array_aggregation_mode": "append",
        }
    }
    out = normalize_step_patch(
        patch, "declare", "initialize_variable", payload, "patients"
    )
    return out["action_initialize_variable"]["variable"].get("is_return_variable")


@pytest.mark.parametrize(
    ("live", "patched", "sent"),
    [
        (True, {"is_return_variable": True}, True),  # `steps get` output, pasted
        (False, {"is_return_variable": False}, False),
        (True, {}, True),
        (False, {}, None),
    ],
)
def test_steps_edit_keeps_the_live_return_variable(
    patch_live_lookups, live, patched, sent
):
    """Every read carries it since Kizen's 2026-11-23 release, and a variable
    rebuilt without it resets to false, so a patch that leaves it out keeps
    the live value."""
    assert _edit_return_variable(live, patched) is sent


@pytest.mark.parametrize("live", [True, False])
def test_steps_edit_applies_a_return_variable_change(patch_live_lookups, live):
    assert _edit_return_variable(live, {"is_return_variable": not live}) is not live


# ---------------------------------------------------------------------------
# Activity types by api_name, and start_automation into an inactive target
# ---------------------------------------------------------------------------

_CALL_ID = "a0000000-0000-4000-8000-0000000000c1"
_FOLLOW_UP_ID = "a0000000-0000-4000-8000-0000000000c2"


def _activity_slot_spec(activity: object, *, goal: bool = False) -> dict:
    trigger = {
        "trigger_type": "activity_logged",
        "order": 0,
        "trigger_activity_logged": {"activity_type": activity},
    }
    overdue = {
        "trigger_type": "scheduled_activity_overdue",
        "order": 1,
        "trigger_scheduled_activity_overdue": {"activity": activity},
    }
    steps: list[dict] = [
        {
            "key": "sched",
            "parent_key": None,
            "step_type": "schedule_activity",
            "order": 0,
            "action_schedule_activity": {
                "activity_type": activity,
                "schedule": {"type": "immediately"},
            },
        }
    ]
    if goal:
        steps.append(
            {
                "key": "wait",
                "parent_key": "sched",
                "step_type": "goal",
                "order": 1,
                "step_goal": {"wait_type": "never", "triggers": [trigger]},
            }
        )
    return {
        "api_name": "activity_slots",
        "name": "Activity Slots",
        "type": "record_based",
        "target_object": "patients",
        "triggers": [{**trigger, "order": 1}, {**overdue, "order": 2}],
        "steps": steps,
    }


def _activity_slot_ids(payload: dict) -> list:
    triggers = {t["type"]: t for t in payload["triggers"]}
    steps = {s["key"]: s for s in payload["steps"]}
    ids = [
        triggers["activity_logged"]["trigger_activity_logged"]["activity_type_id"],
        triggers["scheduled_activity_overdue"]["trigger_scheduled_activity_overdue"][
            "activity"
        ],
        steps["sched"]["action_schedule_activity"]["activity_type_id"],
    ]
    if "wait" in steps:
        goal_trigger = steps["wait"]["step_goal"]["triggers"][0]
        ids.append(goal_trigger["trigger_activity_logged"]["activity_type_id"])
    return ids


def test_activity_types_resolve_by_api_name_in_every_slot(patch_live_lookups):
    ids = _activity_slot_ids(_build(_activity_slot_spec("call", goal=True)))
    assert ids == [_CALL_ID, {"id": _CALL_ID}, _CALL_ID, _CALL_ID]


@pytest.mark.parametrize("ref", [_FOLLOW_UP_ID, {"id": _FOLLOW_UP_ID}])
def test_activity_type_uuids_and_id_dicts_need_no_lookup(monkeypatch, ref):
    def no_lookup(self, identifier):
        raise AssertionError(f"looked up {identifier}")

    monkeypatch.setattr(LiveContext, "activity_type_uuid", no_lookup)
    monkeypatch.setattr(
        "kizen_builder.tools.planners.automations.get_object",
        lambda name: load_fixture("objects/patients.json"),
    )
    ids = _activity_slot_ids(_build(_activity_slot_spec(ref)))
    assert ids == [_FOLLOW_UP_ID, {"id": _FOLLOW_UP_ID}, _FOLLOW_UP_ID]


def test_schedule_activity_activity_type_id_takes_an_api_name(patch_live_lookups):
    spec = _one_step_spec(
        "schedule_activity",
        {"activity_type_id": "follow_up", "schedule": {"type": "immediately"}},
    )
    action = _build(spec)["steps"][0]["action_schedule_activity"]
    assert action["activity_type_id"] == _FOLLOW_UP_ID


def test_unknown_activity_type_is_a_plan_error_naming_the_list_command(
    patch_live_lookups,
):
    with pytest.raises(PlanError) as e:
        _build(_activity_slot_spec("cal"))
    assert str(e.value).startswith("trigger '")
    assert (
        "activity type 'cal' not found — kizen activities list shows the api_names"
        in str(e.value)
    )


def test_activity_type_uuid_asks_kizen_by_api_name():
    import respx

    from tests.conftest import FAKE_BASE_URL

    with respx.mock(assert_all_called=True) as router:
        route = router.get(f"{FAKE_BASE_URL}/api/activities/call").respond(
            json={"id": _CALL_ID, "name": "Call", "api_name": "call"}
        )
        ctx = LiveContext()
        assert ctx.activity_type_uuid("call") == _CALL_ID
        assert ctx.activity_type_uuid("call") == _CALL_ID
    assert route.call_count == 1


# `daily_trigger` is inactive in automations/list.json, `record_test` active.
_INACTIVE_TARGET = "714f5af6-62d6-4e43-9883-142a2954e60a"
_INACTIVE_MESSAGE = (
    "start_automation target 'daily_trigger' is inactive. Kizen rejects the step "
    'with "Automation not found". Run kizen automations activate daily_trigger '
    "first."
)


def _start_block(target: str) -> dict:
    return {"record_source": "this_record", "automation_ids": [target]}


@pytest.mark.parametrize("target", ["daily_trigger", _INACTIVE_TARGET])
def test_create_refuses_a_start_automation_into_an_inactive_target(
    patch_live_lookups, target
):
    spec = _one_step_spec("start_automation", _start_block(target))
    with pytest.raises(PlanError) as e:
        plan_create_automation(spec)
    assert str(e.value) == f"step 'only': {_INACTIVE_MESSAGE}"


def test_an_active_start_automation_target_plans(patch_live_lookups):
    spec = _one_step_spec("start_automation", _start_block("record_test"))
    action = _build(spec)["steps"][0]["action_start_automation"]
    assert action["automation_ids"] == ["0d517638-a465-462f-9c05-37ca64d01f5c"]


def test_steps_add_and_edit_refuse_an_inactive_start_target(patch_live_lookups):
    from kizen_builder.tools.automations import build_wire_step, normalize_step_patch

    block = _start_block("daily_trigger")
    with pytest.raises(PlanError, match="is inactive"):
        build_wire_step(
            {"step_type": "start_automation", "action_start_automation": block},
            _LIVE_PAYLOAD,
            "patients",
        )
    with pytest.raises(PlanError, match="is inactive"):
        normalize_step_patch(
            {"action_start_automation": dict(block)},
            "kick",
            "start_automation",
            _LIVE_PAYLOAD,
            "patients",
        )


def test_update_refuses_and_diff_warns_on_an_inactive_start_target(
    patch_live_lookups, monkeypatch
):
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/branching_test.raw.json")
    rows = [
        *load_fixture("automations/list.json"),
        {"api_name": raw["api_name"], "id": raw["id"], "active": False},
    ]
    monkeypatch.setattr(ma, "list_automations", lambda: rows)
    spec = _branching_test_spec()
    start = next(s for s in spec["steps"] if s["step_type"] == "start_automation")
    start["action_start_automation"]["automation_ids"] = [_INACTIVE_TARGET]

    with pytest.raises(PlanError, match="is inactive"):
        plan_update_automation(spec)
    result = diff_automation(spec)
    assert result["warnings"] == [f"step '{start['key']}': {_INACTIVE_MESSAGE}"]


def test_inactive_start_targets_skips_active_and_unknown_targets():
    from kizen_builder.tools.planners.automations import inactive_start_targets

    rows = [
        {"id": "a", "api_name": "on", "active": True},
        {"id": "b", "api_name": "off", "active": False},
    ]
    steps = [
        {"key": "s1", "type": "start_automation",
         "action_start_automation": {"automation_ids": ["a", "b", "gone"]}},
        {"key": "s2", "type": "change_field_value"},
    ]  # fmt: skip
    [message] = inactive_start_targets(steps, rows)
    assert message.startswith("step 's1': start_automation target 'off' is inactive.")


def test_a_bad_schedule_activity_delay_type_400_lists_the_valid_values():
    """The 400 body as captured live 2026-10-30 for `delay_type: "days"`."""
    from kizen_builder.tools.planners.automations import known_choices_addendum

    raw = {
        "sched": {
            "action_schedule_activity": {
                "schedule": {
                    "with_delay": {"delay_type": ['"days" is not a valid choice.']}
                }
            }
        }
    }
    assert known_choices_addendum(raw) == (
        "Known valid values for schedule_activity.schedule.with_delay.delay_type: "
        "minute, hour, day (source: GET /api/docs/schema, 2026-10-30)."
    )


def test_read_back_verbs_warn_about_an_inactive_start_target():
    """`show` and `roundtrip` don't refuse: Kizen 400s the PUT, so they say
    why before it is sent. `activate` warns too, because Kizen accepts its
    PATCH; `deactivate` doesn't."""
    import respx

    from kizen_builder.tools import automations as auto_tools
    from tests.conftest import AUTOMATIONS_URL

    raw = load_fixture("automations/branching_test.raw.json")
    start = next(s for s in raw["steps"] if s.get("action_start_automation"))
    target = start["action_start_automation"]["automations"][0]["id"]
    start_key = synthesize_step_keys(raw)[start["id"]]
    rows = [
        {"id": raw["id"], "api_name": raw["api_name"], "active": True},
        {"id": target, "api_name": "the_target", "active": False},
    ]
    with respx.mock() as router:
        router.get(AUTOMATIONS_URL).respond(json={"results": rows, "next": None})
        router.get(f"{AUTOMATIONS_URL}/{raw['id']}").respond(json=raw)
        results = [
            auto_tools.show_automation(raw["api_name"]),
            auto_tools.roundtrip_automation(raw["api_name"]),
            auto_tools.set_active(raw["api_name"], True),
        ]
        deactivate = auto_tools.set_active(raw["api_name"], False)
    for result in results:
        [warning] = result["warnings"]
        assert "start_automation target 'the_target' is inactive." in warning
    assert results[-1]["warnings"] == [
        f"step '{start_key}': start_automation target 'the_target' is inactive. "
        "Run kizen automations activate the_target first."
    ]
    assert "warnings" not in deactivate


def test_read_back_verbs_warn_about_a_step_on_a_deprecated_model():
    """`show`, `roundtrip` and the `steps` verbs name the catalog's suggested
    replacement; a `steps edit` that changes the model clears the warning."""
    import respx

    from kizen_builder.tools import automations as auto_tools
    from tests.conftest import AUTOMATIONS_URL

    raw = load_fixture("automations/llm_comparison.raw.json")
    llm = next(s for s in raw["steps"] if s["step_type"] == "call_llm")
    llm["action_call_llm"].update(model_name="kizen/pro", is_model_deprecated=True)
    rows = [{"id": raw["id"], "api_name": raw["api_name"], "active": True}]

    def change_model(payload, _raw):
        step = next(s for s in payload["steps"] if s["id"] == llm["id"])
        step["action_call_llm"]["model_name"] = "kizen/lite"

    with respx.mock() as router:
        router.get(AUTOMATIONS_URL).respond(json={"results": rows, "next": None})
        router.get(f"{AUTOMATIONS_URL}/metadata").respond(
            json=_llm_catalog({"kizen/pro": "kizen/lite"})
        )
        router.get(f"{AUTOMATIONS_URL}/{raw['id']}").respond(json=raw)
        results = [
            auto_tools.show_automation(raw["api_name"]),
            auto_tools.roundtrip_automation(raw["api_name"]),
            auto_tools.patch_steps(raw["api_name"], lambda payload, raw: None),
        ]
        edited = auto_tools.patch_steps(raw["api_name"], change_model)
    key = next(s["key"] for s in results[0]["payload"]["steps"] if s["id"] == llm["id"])
    for result in results:
        assert result["warnings"] == [
            f"step '{key}' uses kizen/pro, which Kizen has deprecated. Kizen "
            "refuses to save a step on a deprecated model, so change its "
            "model_name to kizen/lite."
        ]
    assert "warnings" not in edited


def test_a_live_llm_decision_on_a_deprecated_model_warns():
    from kizen_builder.translate import deprecated_model_warnings

    decision = {"type": "llm_decision", "llm_decision": {"model_name": "kizen/pro"}}
    raw = {"steps": [{"id": "c", "step_type": "condition",
                      "step_condition": copy.deepcopy(decision)}]}  # fmt: skip
    raw["steps"][0]["step_condition"]["llm_decision"]["is_model_deprecated"] = True
    steps = [{"id": "c", "key": "decide", "type": "condition",
              "step_condition": decision}]  # fmt: skip
    rows = [{"model_value": "kizen/pro", "suggested_replacement": None}]
    assert deprecated_model_warnings(raw, steps, lambda: rows) == [
        "step 'decide' uses kizen/pro, which Kizen has deprecated. Kizen refuses "
        "to save a step on a deprecated model, so change its model_name "
        "(kizen automations llm-models lists the current ones)."
    ]
    assert deprecated_model_warnings(raw, steps, lambda: rows, skip={"decide"}) == []


def test_a_live_step_on_a_current_model_reads_no_catalog():
    from kizen_builder.translate import deprecated_model_warnings, live_to_payload

    raw = load_fixture("automations/llm_comparison.raw.json")
    for step in raw["steps"]:
        block = step.get("action_call_llm") or step.get(
            "action_file_content_extraction"
        )
        if block:
            block["is_model_deprecated"] = False
    payload = live_to_payload(raw)

    def no_catalog():
        raise AssertionError("read the catalog")

    assert deprecated_model_warnings(raw, payload["steps"], no_catalog) == []


def test_live_build_reports_every_step_it_cannot_build(patch_live_lookups, monkeypatch):
    """A step the live build refuses doesn't hide the steps after it."""
    from kizen_builder.tools.planners import automations as planner

    real = planner._build_step_payload

    def refuse_two(step, auto, ctx):
        if step.key in ("first", "third"):
            raise PlanError(f"step '{step.key}': no such field 'missing_{step.key}'")
        return real(step, auto, ctx)

    monkeypatch.setattr(planner, "_build_step_payload", refuse_two)
    spec = {
        "api_name": "x",
        "name": "X",
        "type": "global",
        "triggers": [{"trigger_type": "manual", "order": 0}],
        "steps": [
            _s("first", None, "delay", 0),
            _s("second", "first", "delay", 0),
            _s("third", "second", "delay", 0),
        ],
    }
    with pytest.raises(SpecProblems) as e:
        _build(spec)
    assert [(f.step, f.index, f.message) for f in e.value.errors] == [
        ("first", 0, "no such field 'missing_first'"),
        ("third", 2, "no such field 'missing_third'"),
    ]


# document_sets fixture: a many_to_one to Contacts and one to Deals.
_CONTACT_REL = "d93b2ec4-42a6-4772-af2f-f922b10cc12d"
_DEAL_REL = "9e3788f0-1889-4ab5-bf86-4a01e07ee7c4"


def _document_set_step(step_type: str, block: dict) -> dict:
    spec = _one_step_spec(step_type, block)
    spec["target_object"] = "document_sets"
    action = _build(spec)["steps"][0]
    return action[_block_field_for(step_type)]


def test_archive_record_resolves_relationship_field_refs(patch_live_lookups):
    action = _document_set_step(
        "archive_record",
        {
            "record_source": "related_object_field",
            "relationship_fields": ["document_sets.primary_deal_record"],
        },
    )
    assert action == {
        "record_source": "related_object_field",
        "relationship_field_ids": [_DEAL_REL],
    }


def test_archive_record_from_a_variable(patch_live_lookups):
    action = _document_set_step(
        "archive_record",
        {"record_source": "automation_variable", "automation_variable_name": "rec"},
    )
    assert action == {
        "record_source": "automation_variable",
        "relationship_field_ids": [],
        "automation_variable_name": "rec",
    }


@pytest.mark.parametrize(
    ("source", "needs"),
    [
        ("related_object_field", "relationship_fields"),
        ("automation_variable", "automation_variable_name"),
    ],
)
def test_archive_record_source_needs_its_key(source, needs):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=needs):
        AutomationDef.model_validate(
            _one_step_spec("archive_record", {"record_source": source})
        )


@pytest.mark.parametrize(
    ("step_type", "message_key"),
    [("send_related_contact_email", "email"), ("send_related_contact_text", "text")],
)
@pytest.mark.parametrize(
    "contact_field",
    ["document_sets.primary_contact_record", "primary_contact_record", _CONTACT_REL],
)
def test_send_to_contact_field_resolves_to_a_uuid(
    patch_live_lookups, step_type, message_key, contact_field
):
    action = _document_set_step(
        step_type,
        {"send_to_contact_field": contact_field, message_key: _MESSAGE_ID},
    )
    assert action["send_to_contact_field"] == _CONTACT_REL
    assert action[message_key] == {"id": _MESSAGE_ID}


@pytest.mark.parametrize(
    ("step_type", "message_key"),
    [("send_related_contact_email", "email"), ("send_related_contact_text", "text")],
)
def test_send_to_contact_field_is_required(patch_live_lookups, step_type, message_key):
    with pytest.raises(PlanError) as e:
        _document_set_step(step_type, {message_key: _MESSAGE_ID})
    assert str(e.value) == (
        "step 'only': send_to_contact_field is required: the relationship field "
        "that points at the contact. Candidates on document_sets: "
        "primary_contact_record."
    )


def test_send_related_contact_text_takes_relationship_field_ref(patch_live_lookups):
    action = _document_set_step(
        "send_related_contact_text",
        {"relationship_field_ref": "primary_contact_record", "text": _MESSAGE_ID},
    )
    assert action == {
        "send_to_contact_field": _CONTACT_REL,
        "text": {"id": _MESSAGE_ID},
    }


@pytest.mark.parametrize("step_type", ["initialize_variable", "update_variable"])
@pytest.mark.parametrize(
    "source",
    [
        {"field_ref": "document_sets.primary_deal_record"},
        {"field_ref": "primary_deal_record"},
        {"field_id": _DEAL_REL},
    ],
)
def test_field_value_source_sends_field(patch_live_lookups, step_type, source):
    block = {
        "variable": {"name": "deal", "data_type": "string"},
        "sources": [
            {
                "source_type": "field_value",
                "source_subtype": "this_record_field",
                **source,
            }
        ],
    }
    (wire,) = _document_set_step(step_type, block)["sources"]
    assert wire == {
        "source_type": "field_value",
        "source_subtype": "this_record_field",
        "field": _DEAL_REL,
    }


# ---------------------------------------------------------------------------
# The HTML side of a step text, which the builder's editor opens (confirmed
# live 2026-11-25)
# ---------------------------------------------------------------------------

_MRN_SPAN = (
    '<span class="kzn-merge-field" '
    'data-merge-field-fallback-label="Medical Record Number (MRN)" '
    'data-merge-field-relationship="custom_objects.mrn">{{ custom_objects.mrn }}</span>'
)


def _static(value: object, subtype: str = "string", **extra: object) -> dict:
    return {
        "source_type": "static",
        "source_subtype": subtype,
        "value": value,
        **extra,
    }


def _variable_block(source: dict) -> dict:
    return {"variable": {"name": "note", "data_type": "string"}, "sources": [source]}


@pytest.mark.parametrize("step_type", ["initialize_variable", "update_variable"])
def test_a_string_static_source_gets_the_value_html_the_editor_reads(
    patch_live_lookups, step_type
):
    """A newline is a new paragraph and an empty line an empty one, as in
    the kitchen-sink fixture's static source."""
    block = _variable_block(_static("For\n{{ custom_objects.mrn }}\n\nend"))
    payload = _build(_one_step_spec(step_type, block))
    (source,) = payload["steps"][0][_block_field_for(step_type)]["sources"]
    assert source["value_html"] == f"<p>For</p><p>{_MRN_SPAN}</p><p></p><p>end</p>"


@pytest.mark.parametrize(
    "source",
    [_static("True", "boolean"), _static("4", "number"), _static(["a", "b"])],
    ids=["boolean", "number", "list"],
)
def test_other_static_sources_get_no_value_html(patch_live_lookups, source):
    block = _variable_block(source)
    payload = _build(_one_step_spec("initialize_variable", block))
    (sent,) = payload["steps"][0]["action_initialize_variable"]["sources"]
    assert "value_html" not in sent


def test_a_ui_saved_static_source_keeps_its_value_html_byte_for_byte(
    patch_live_lookups,
):
    """The builder's HTML ends in an empty paragraph the plain value lacks;
    their text still matches."""
    raw = load_fixture("automations/kitchen_sink_triggers.raw.json")
    (ui,) = [
        src
        for s in raw["steps"]
        if s["step_type"] == "initialize_variable"
        for src in s["action_initialize_variable"]["sources"]
        if (src.get("value_html") or "").startswith("<p>text with merge fields")
    ]
    source = _static(ui["value"], value_html=ui["value_html"])
    payload = _build(_one_step_spec("initialize_variable", _variable_block(source)))
    (sent,) = payload["steps"][0]["action_initialize_variable"]["sources"]
    assert sent["value_html"] == ui["value_html"]


def test_a_ui_saved_extraction_prompt_keeps_its_paragraphs(patch_live_lookups):
    """The plain prompt drops the paragraph breaks its HTML keeps."""
    raw = load_fixture("automations/llm_comparison.raw.json")
    ui = next(
        s["action_file_content_extraction"]
        for s in raw["steps"]
        if s["step_type"] == "file_content_extraction"
        and "</p><p>" in s["action_file_content_extraction"]["html_prompt"]
    )
    assert ui["prompt"] not in ui["html_prompt"]
    block = {
        "model_name": "kizen/pro",
        "prompt": ui["prompt"],
        "html_prompt": ui["html_prompt"],
        "input_field_ref": "patients.mrn",
    }
    payload = _build(_one_step_spec("file_content_extraction", block))
    sent = payload["steps"][0]["action_file_content_extraction"]
    assert sent["html_prompt"] == ui["html_prompt"]


def test_an_llm_decision_prompt_gets_html_prompt(patch_live_lookups):
    block = {
        "type": "llm_decision",
        "llm_decision": {
            "model_name": "kizen/pro",
            "prompt": "Is {{ custom_objects.mrn }} urgent?\nAnswer yes or no.",
        },
    }
    payload = _build(_one_step_spec("condition", block))
    decision = payload["steps"][0]["step_condition"]["llm_decision"]
    assert decision["html_prompt"] == (
        f"<p>Is {_MRN_SPAN} urgent?</p><p>Answer yes or no.</p>"
    )


def test_a_new_entity_name_gets_its_html(patch_live_lookups):
    block = {
        "target_object": "patients",
        "context_entity_field": "patients.mrn",
        "new_entity_name": "Follow-up for {{ entity_record.mrn }}",
    }
    payload = _build(_one_step_spec("create_related_entity", block))
    sent = payload["steps"][0]["action_create_related_entity"]
    assert sent["new_entity_name_html"] == (
        '<p>Follow-up for <span class="kzn-merge-field" '
        'data-merge-field-fallback-label="Medical Record Number (MRN)" '
        'data-merge-field-relationship="entity_record.mrn">{{ entity_record.mrn }}'
        "</span></p>"
    )


def test_steps_add_and_edit_follow_an_edited_prompt(patch_live_lookups):
    """A `steps get` block whose plain prompt was edited: the HTML follows."""
    from kizen_builder.tools.automations import build_wire_step, normalize_step_patch

    block = {
        "model_name": "kizen/lite",
        "prompt": "Repeat {{ custom_objects.mrn }}",
        "html_prompt": f"<p>Echo {_MRN_SPAN}</p>",
    }
    added = build_wire_step(
        {"step_type": "call_llm", "action_call_llm": dict(block)},
        _LIVE_PAYLOAD,
        "patients",
    )
    edited = normalize_step_patch(
        {"action_call_llm": dict(block)}, "llm", "call_llm", _LIVE_PAYLOAD, "patients"
    )
    for step in (added, edited):
        assert step["action_call_llm"]["html_prompt"] == f"<p>Repeat {_MRN_SPAN}</p>"


# ---------------------------------------------------------------------------
# call_automation and return_values (confirmed live 2026-12-08)
# ---------------------------------------------------------------------------

_PATIENTS = load_fixture("objects/patients.json")
_PATIENT_FIELD = {f["api_name"]: f["id"] for f in _PATIENTS["fields"]}
_ENCOUNTER_NAME = "33081892-05e3-403c-94ed-10f36057e4bf"
# Active and inactive in automations/list.json.
_RECORD_TEST = "0d517638-a465-462f-9c05-37ca64d01f5c"
_DAILY_TRIGGER = "714f5af6-62d6-4e43-9883-142a2954e60a"


def _declare(key: str, parent: str | None, name: str, **variable) -> dict:
    return {
        "key": key,
        "step_type": "initialize_variable",
        "order": 0,
        "parent_key": parent,
        "action_initialize_variable": {
            "sources": [],
            "variable": {"name": name, "data_type": "string", **variable},
        },
    }


def _call_spec(step_type: str, block: dict, **top) -> dict:
    """`msg` and `out` (a return variable), `rec` (a patients record), then
    one step."""
    steps = [
        _declare("v1", None, "msg"),
        _declare("v2", "v1", "out", is_return_variable=True),
        _declare("v3", "v2", "rec", data_type="entity", data_subtype="patients"),
        {
            "key": "s",
            "step_type": step_type,
            "order": 3,
            "parent_key": "v3",
            _block_field_for(step_type): block,
        },
    ]
    for i, step in enumerate(steps):
        step["order"] = i
    return {
        "api_name": "caller",
        "name": "Caller",
        "type": "record_based",
        "target_object": "patients",
        "steps": steps,
        **top,
    }


def _to_out(source: dict) -> dict:
    return {
        "source": source,
        "destination": {"type": "automation_variable", "variable": "out"},
    }


# Each value-source type, as a spec gives it and as it is sent.
_SOURCES = [
    pytest.param(
        {"type": "automation_variable", "variable": "msg"},
        {"type": "automation_variable", "variable": "msg"},
        id="automation_variable",
    ),
    pytest.param(
        {"type": "context_entity_field", "field": "patients.date_of_birth"},
        {"type": "context_entity_field", "field": _PATIENT_FIELD["date_of_birth"]},
        id="context_entity_field",
    ),
    pytest.param(
        {
            "type": "related_object_field",
            "relationship_field": "patients.encounters",
            "field": "encounters.name",
        },
        {
            "type": "related_object_field",
            "relationship_field": _PATIENT_FIELD["encounters"],
            "field": _ENCOUNTER_NAME,
        },
        id="related_object_field",
    ),
    pytest.param(
        {
            "type": "automation_entity_variable_field",
            "variable": "rec",
            "field": "patients.name",
        },
        {
            "type": "automation_entity_variable_field",
            "variable": "rec",
            "field": _PATIENT_FIELD["name"],
        },
        id="automation_entity_variable_field",
    ),
    pytest.param(
        {"type": "specific_value", "value": "hi", "value_datatype": "string"},
        {"type": "specific_value", "value": "hi", "value_datatype": "string"},
        id="specific_value",
    ),
    pytest.param({"type": "blank"}, {"type": "blank"}, id="blank"),
]


@pytest.mark.parametrize(("source", "sent"), _SOURCES)
def test_return_values_sends_each_source_type(patch_live_lookups, source, sent):
    payload = _build(_call_spec("return_values", {"assignments": [_to_out(source)]}))
    assert payload["steps"][-1]["action_return_values"] == {
        "assignments": [
            {
                "source": sent,
                "destination": {"type": "automation_variable", "variable": "out"},
                "is_required": False,
            }
        ]
    }


def test_return_values_sends_after_return_only_when_set(patch_live_lookups):
    block = {"after_return": "stop", "assignments": [_to_out({"type": "blank"})]}
    sent = _build(_call_spec("return_values", block))["steps"][-1]
    assert sent["action_return_values"]["after_return"] == "stop"
    assert sent["prefix"] == "action"


@pytest.mark.parametrize("given", ["notify_continue", "silent_continue"])
def test_return_values_only_pauses_on_failure(patch_live_lookups, given):
    """Kizen 400s any other `action_on_failure` on a return_values step."""
    from kizen_builder.translate import live_to_payload

    spec = _call_spec("return_values", {"assignments": [_to_out({"type": "blank"})]})
    spec["steps"][-1]["action_on_failure"] = given
    assert _build(spec)["steps"][-1]["action_on_failure"] == "notify_pause"

    live = load_fixture("automations/return_values.raw.json")
    for step in live["steps"]:
        step["action_on_failure"] = given
    sent = live_to_payload(live)["steps"]
    assert {s["action_on_failure"] for s in sent if s["type"] == "return_values"} == {
        "notify_pause"
    }


def _call_block(**block) -> dict:
    return {"target_automation": "record_test", **block}


@pytest.mark.parametrize(("source", "sent"), _SOURCES)
def test_call_automation_sends_each_override_source_type(
    patch_live_lookups, source, sent
):
    override = {
        "source": source,
        "destination": {"type": "automation_variable", "variable": "callee_var"},
    }
    block = _call_block(
        target_record_source={"type": "context_entity"},
        variable_overrides=[override],
    )
    assert _build(_call_spec("call_automation", block))["steps"][-1][
        "action_call_automation"
    ] == {
        "target_automation_id": _RECORD_TEST,
        "target_record_source": {"type": "context_entity"},
        "variable_overrides": [{**override, "source": sent}],
        "return_value_assignments": [],
    }


@pytest.mark.parametrize(
    ("destination", "sent"),
    [p for p in _SOURCES if p.id not in ("specific_value", "blank")],
)
def test_call_automation_sends_each_capture_destination_type(
    patch_live_lookups, destination, sent
):
    capture = {
        "source": {"type": "automation_variable", "variable": "callee_out"},
        "destination": destination,
        "is_required": True,
    }
    block = _call_block(return_value_assignments=[capture])
    assert _build(_call_spec("call_automation", block))["steps"][-1][
        "action_call_automation"
    ]["return_value_assignments"] == [
        {**capture, "destination": sent, "value_resolution": "overwrite"}
    ]


@pytest.mark.parametrize(
    ("source", "sent"),
    [
        ({"type": "context_entity"}, {"type": "context_entity"}),
        (
            {"type": "automation_variable", "variable": "rec"},
            {"type": "automation_variable", "variable": "rec"},
        ),
        (
            {"type": "context_entity_field", "field": "patients.encounters"},
            {"type": "context_entity_field", "field": _PATIENT_FIELD["encounters"]},
        ),
    ],
)
def test_call_automation_sends_each_record_source(patch_live_lookups, source, sent):
    block = _call_block(target_record_source=source)
    built = _build(_call_spec("call_automation", block))["steps"][-1]
    assert built["action_call_automation"]["target_record_source"] == sent


@pytest.mark.parametrize(
    "target", ["record_test", _RECORD_TEST, {"id": _RECORD_TEST, "name": "x"}]
)
def test_call_automation_target_is_sent_as_its_uuid(patch_live_lookups, target):
    block = {"target_automation": target}
    built = _build(_call_spec("call_automation", block))["steps"][-1]
    assert built["action_call_automation"] == {
        "target_automation_id": _RECORD_TEST,
        "variable_overrides": [],
        "return_value_assignments": [],
    }


def test_call_automation_refuses_an_unknown_target(patch_live_lookups):
    with pytest.raises(
        PlanError, match="call_automation references unknown automation 'nope'"
    ):
        _build(_call_spec("call_automation", {"target_automation": "nope"}))


@pytest.mark.parametrize(
    ("step_type", "block"),
    [
        (
            "return_values",
            {
                "assignments": [
                    {**_to_out({"type": "blank"}), "value_resolution": "overwrite"}
                ]
            },
        ),
        (
            "call_automation",
            _call_block(
                variable_overrides=[
                    {
                        "source": {"type": "blank"},
                        "destination": {"type": "automation_variable", "variable": "x"},
                        "value_resolution": "overwrite",
                    }
                ]
            ),
        ),
    ],
    ids=["return_values", "variable_override"],
)
def test_value_resolution_where_kizen_refuses_it_fails_validation(step_type, block):
    with pytest.raises(ValueError, match="takes no value_resolution"):
        AutomationDef.model_validate(_call_spec(step_type, block))


@pytest.mark.parametrize(
    ("assigned", "message"),
    [
        ([], "missing: out"),
        (["out", "msg"], "not return variables: msg"),
        (["out", "out"], "more than once: out"),
    ],
)
def test_return_values_must_assign_each_return_variable_once(
    patch_live_lookups, assigned, message
):
    from kizen_builder.tools.automations import build_wire_step

    block = {
        "assignments": [
            {
                "source": {"type": "blank"},
                "destination": {"type": "automation_variable", "variable": name},
            }
            for name in assigned
        ]
    }
    spec = _call_spec("return_values", block)
    expected = (
        f"return_values step 's' must give each return variable one value; {message}"
    )
    with pytest.raises(PlanError) as e:
        _build(spec)
    assert str(e.value) == expected
    valid = _call_spec("return_values", {"assignments": [_to_out({"type": "blank"})]})
    payload = {**_LIVE_PAYLOAD, "steps": _build(valid)["steps"][:3]}
    with pytest.raises(PlanError, match=re.escape(message)):
        build_wire_step(
            {"step_type": "return_values", "action_return_values": block},
            payload,
            "patients",
        )


@pytest.fixture
def return_values_live(patch_live_lookups, monkeypatch):
    """The UI-built Return Values capture as the live automation: two return
    variables, a `continue` step and a `stop` one, `repeated_return_behavior:
    fail`."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/return_values.raw.json")
    raw["custom_object"].update(id=_PATIENTS["id"], name="patients")
    listing = [*ma.list_automations(), {"id": raw["id"], "api_name": raw["api_name"]}]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


@pytest.fixture
def call_automation_live(patch_live_lookups, monkeypatch):
    """The UI-built Call Agentic Workflow capture as the live automation, its
    target listed inactive."""
    import kizen_builder.tools.planners.automations as ma

    raw = load_fixture("automations/call_automation.raw.json")
    raw["custom_object"].update(id=_PATIENTS["id"], name="patients")
    target = raw["steps"][-1]["action_call_automation"]["target_automation"]
    listing = [
        *ma.list_automations(),
        {"id": raw["id"], "api_name": raw["api_name"], "active": False},
        {"id": target["id"], "api_name": "return_values", "active": False},
    ]
    monkeypatch.setattr(ma, "list_automations", lambda: listing)
    monkeypatch.setattr(ma, "get_automation", lambda api_name: {"raw": raw})
    return raw


def _patients_capture_spec(raw: dict) -> dict:
    spec = _capture_spec(raw)
    spec["target_object"] = "patients"
    return spec


_INACTIVE_CALL_MESSAGE = (
    "step 's02_call_automation': call_automation target 'return_values' is "
    'inactive. Each run will pause with "Called agentic workflow is deleted or '
    'inactive" until you run kizen automations activate return_values.'
)


def test_diff_of_the_unchanged_return_values_capture_is_empty(return_values_live):
    assert diff_automation(_patients_capture_spec(return_values_live))["diff"] == []


def test_diff_of_the_unchanged_call_automation_capture_is_empty(call_automation_live):
    result = diff_automation(_patients_capture_spec(call_automation_live))
    assert result["diff"] == []
    assert result["warnings"] == [_INACTIVE_CALL_MESSAGE]


def test_update_warns_about_an_inactive_call_target(call_automation_live):
    (op,) = plan_update_automation(
        _patients_capture_spec(call_automation_live)
    ).operations
    assert _INACTIVE_CALL_MESSAGE in op.preview["warnings"]


def test_create_warns_about_an_inactive_call_target(patch_live_lookups):
    block = {"target_automation": "daily_trigger"}
    (op,) = plan_create_automation(_call_spec("call_automation", block)).operations
    assert (
        op.payload["steps"][-1]["action_call_automation"]["target_automation_id"]
        == _DAILY_TRIGGER
    )
    assert op.preview["warnings"] == [
        "step 's': call_automation target 'daily_trigger' is inactive. Each run "
        'will pause with "Called agentic workflow is deleted or inactive" until '
        "you run kizen automations activate daily_trigger."
    ]


def test_update_keeps_the_live_after_return_and_return_variables(
    return_values_live,
):
    """A PUT that leaves out `after_return` resets it to continue, and one that
    leaves out `is_return_variable` resets the variable to false (confirmed
    live 2026-12-08 and 2026-11-25)."""
    spec = _patients_capture_spec(return_values_live)
    for step in spec["steps"]:
        step.get("action_return_values", {}).pop("after_return", None)
        variable = step.get("action_initialize_variable", {}).get("variable", {})
        variable.pop("is_return_variable", None)
    (op,) = plan_update_automation(spec).operations
    sent = op.payload["steps"]
    assert [
        s["action_return_values"]["after_return"]
        for s in sent
        if s["type"] == "return_values"
    ] == ["continue", "stop"]
    assert {
        s["action_initialize_variable"]["variable"]["name"]
        for s in sent
        if s["type"] == "initialize_variable"
        and s["action_initialize_variable"]["variable"].get("is_return_variable")
    } == {"out_msg", "out_date"}
    assert op.payload["repeated_return_behavior"] == "fail"


def test_update_sends_a_repeated_return_behavior_the_spec_sets(return_values_live):
    spec = _patients_capture_spec(return_values_live)
    spec["repeated_return_behavior"] = "skip"
    (op,) = plan_update_automation(spec).operations
    assert op.payload["repeated_return_behavior"] == "skip"


def test_live_payload_carries_repeated_return_behavior():
    """`roundtrip` and the `steps` verbs PUT this payload, and Kizen 400s one
    without the key once a Return Values step exists (confirmed live
    2026-12-08)."""
    from kizen_builder.translate import live_to_payload

    raw = load_fixture("automations/return_values.raw.json")
    payload = live_to_payload(raw)
    assert payload["repeated_return_behavior"] == "fail"
    assert "is_callable" not in payload


@pytest.mark.parametrize(
    ("top", "sent"),
    [({}, "skip"), ({"repeated_return_behavior": "fail"}, "fail")],
)
def test_create_sends_repeated_return_behavior_with_a_return_values_step(
    patch_live_lookups, top, sent
):
    spec = _call_spec(
        "return_values", {"assignments": [_to_out({"type": "blank"})]}, **top
    )
    (op,) = plan_create_automation(spec).operations
    assert op.payload["repeated_return_behavior"] == sent
    shown = "repeated_return_behavior: 'skip' (there is a return_values step)"
    assert (shown in op.preview.get("defaults", [])) == (not top)


def test_create_without_a_return_values_step_leaves_repeated_return_behavior_out(
    patch_live_lookups,
):
    (op,) = plan_create_automation(
        _call_spec("call_automation", {"target_automation": "record_test"})
    ).operations
    assert "repeated_return_behavior" not in op.payload


def test_read_back_verbs_warn_about_an_inactive_call_target():
    """`show`, `roundtrip`, `activate` and the `steps` verbs all warn: Kizen
    saves the step, and each run pauses."""
    import respx

    from kizen_builder.tools import automations as auto_tools
    from tests.conftest import AUTOMATIONS_URL

    raw = load_fixture("automations/call_automation.raw.json")
    target = raw["steps"][-1]["action_call_automation"]["target_automation"]
    rows = [
        {"id": raw["id"], "api_name": raw["api_name"], "active": True},
        {"id": target["id"], "api_name": "return_values", "active": False},
    ]
    with respx.mock() as router:
        router.get(AUTOMATIONS_URL).respond(json={"results": rows, "next": None})
        router.get(f"{AUTOMATIONS_URL}/{raw['id']}").respond(json=raw)
        results = [
            auto_tools.show_automation(raw["api_name"]),
            auto_tools.roundtrip_automation(raw["api_name"]),
            auto_tools.set_active(raw["api_name"], True),
            auto_tools.patch_steps(raw["api_name"], lambda payload, before: {}),
        ]
    for result in results:
        assert result["warnings"] == [_INACTIVE_CALL_MESSAGE]


def test_known_choices_reach_into_a_list_item():
    from kizen_builder.tools.planners.automations import known_choices_addendum

    raw = {
        "s": {
            "action_call_automation": {
                "return_value_assignments": [
                    {},
                    {"value_resolution": ['"keep" is not a valid choice.']},
                ]
            }
        }
    }
    assert known_choices_addendum(raw) == (
        "Known valid values for call_automation.return_value_assignments[]."
        "value_resolution: overwrite, overwrite_except_null, update_if_blank, "
        "add_only (source: GET /api/docs/schema, 2026-12-08)."
    )
