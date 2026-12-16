"""Tests for step-level graph surgery (tools/steps.py).

Every mutation here was also exercised live against a disposable test env:
chain/branch/leaf inserts, splice removals with
branch inheritance and go_to retargeting, cascade subtree removal, and the
server rules the validator encodes (go_to may not target initialize_variable;
initialize_variable steps must lead the automation).
"""

from __future__ import annotations

import copy
import json

import pytest
from typer.testing import CliRunner

from kizen_builder import cli
from kizen_builder.tools import automations as auto_tools
from kizen_builder.tools.plans import PlanError
from kizen_builder.tools.steps import (
    children_of,
    edit_step,
    find_step,
    insert_step,
    remove_step,
    subtree_keys,
    synthesize_key,
)
from kizen_builder.translate import (
    live_to_payload,
    resolve_exit_loop_targets,
    validate_payload,
)
from tests.conftest import load_fixture


@pytest.fixture()
def kitchen() -> dict:
    """Fresh translated kitchen-sink payload per test (mutations allowed)."""
    return live_to_payload(load_fixture("automations/kitchen_sink_triggers.raw.json"))


def _key_of(payload: dict, step_type: str, idx: int = 0) -> str:
    return [s for s in payload["steps"] if s["type"] == step_type][idx]["key"]


def _mk_stop(payload: dict) -> dict:
    return {
        "key": synthesize_key(payload, "stop_execution"),
        "type": "stop_execution",
        "prefix": "action",
        "parent_yes_no": "",
        "parent_condition": "",
        "order": 0,
        "action_on_failure": "notify_continue",
        "should_skip_execution": False,
        "goal_type": False,
        "user_description": "",
        "action_stop_execution": {},
    }


def test_find_step_unknown_key_raises(kitchen: dict) -> None:
    with pytest.raises(PlanError, match="no step with key"):
        find_step(kitchen, "s99_nope")


def test_remove_linear_step_splices(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    dead = find_step(kitchen, delay)
    kids_before = [c["key"] for c in children_of(kitchen, delay)]
    report = remove_step(kitchen, delay)
    assert report["removed"] == [delay]
    for kid in kids_before:
        assert find_step(kitchen, kid)["parent_key"] == dead["parent_key"]
    assert validate_payload(kitchen) == []


def test_remove_branch_head_inherits_branch(kitchen: dict) -> None:
    """Removing the first step of a yes/no branch moves its child into the
    same branch position (live-proven: the UI renders the branch intact)."""
    head = next(
        s
        for s in kitchen["steps"]
        if s.get("parent_yes_no")
        and s["type"] not in ("condition", "goal")
        and children_of(kitchen, s["key"], branch="")
    )
    child = children_of(kitchen, head["key"], branch="")[0]
    assert not child.get("parent_yes_no")
    remove_step(kitchen, head["key"])
    assert child["parent_key"] == head["parent_key"]
    assert child["parent_yes_no"] == head["parent_yes_no"]
    assert validate_payload(kitchen) == []


def test_remove_condition_with_children_refuses(kitchen: dict) -> None:
    cond = next(
        s["key"]
        for s in kitchen["steps"]
        if s["type"] == "condition" and children_of(kitchen, s["key"])
    )
    with pytest.raises(PlanError, match="orphan its yes/no branches"):
        remove_step(kitchen, cond)


def test_remove_cascade_takes_whole_subtree(kitchen: dict) -> None:
    cond = next(
        s["key"]
        for s in kitchen["steps"]
        if s["type"] == "condition" and children_of(kitchen, s["key"])
    )
    doomed = set(subtree_keys(kitchen, cond))
    assert len(doomed) > 1
    report = remove_step(kitchen, cond, cascade=True)
    assert set(report["removed"]) == doomed
    remaining = {s["key"] for s in kitchen["steps"]}
    assert not doomed & remaining
    assert validate_payload(kitchen) == []


def test_remove_retargets_gotos(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    parent = find_step(kitchen, delay)["parent_key"]
    goto = _mk_stop(kitchen)
    goto["key"] = "s99_go_to_automation_step"
    goto["type"] = "go_to_automation_step"
    del goto["action_stop_execution"]
    goto["action_go_to_automation_step"] = {"step_key": delay}
    leaf = max(kitchen["steps"], key=lambda s: s["order"])
    insert_step(kitchen, goto, parent_key=leaf["key"], adopt_children=False)

    if find_step(kitchen, parent)["type"] == "initialize_variable":
        # Live-discovered server rule: go_to may not land on an
        # initialize_variable step, so the splice must refuse.
        with pytest.raises(PlanError, match="initialize_variable"):
            remove_step(kitchen, delay)
    else:
        report = remove_step(kitchen, delay)
        assert report["retargeted_gotos"] == [goto["key"]]
        assert goto["action_go_to_automation_step"]["step_key"] == parent


def test_insert_into_chain_adopts_children(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    kids_before = [c["key"] for c in children_of(kitchen, delay)]
    new = _mk_stop(kitchen)
    report = insert_step(kitchen, new, parent_key=delay)
    assert report["adopted"] == kids_before
    for kid in kids_before:
        assert find_step(kitchen, kid)["parent_key"] == new["key"]
    orders = sorted(s["order"] for s in kitchen["steps"])
    assert orders == list(range(len(kitchen["steps"])))
    assert validate_payload(kitchen) == []


def test_insert_into_branch(kitchen: dict) -> None:
    cond = next(
        s["key"]
        for s in kitchen["steps"]
        if s["type"] == "condition" and children_of(kitchen, s["key"], "yes")
    )
    yes_before = [c["key"] for c in children_of(kitchen, cond, "yes")]
    new = _mk_stop(kitchen)
    report = insert_step(kitchen, new, parent_key=cond, branch="yes")
    assert new["parent_yes_no"] == "yes"
    assert set(report["adopted"]) == set(yes_before)
    for kid in yes_before:
        moved = find_step(kitchen, kid)
        assert moved["parent_key"] == new["key"]
        assert moved["parent_yes_no"] == ""
    assert validate_payload(kitchen) == []


def _mk_branching(payload: dict, step_type: str) -> dict:
    """A copy of the payload's first condition or goal, as a new step."""
    step = copy.deepcopy(next(s for s in payload["steps"] if s["type"] == step_type))
    step.pop("id", None)
    for trigger in (step.get("step_goal") or {}).get("triggers") or []:
        trigger.pop("id", None)
    step["key"] = synthesize_key(payload, step_type)
    return step


@pytest.mark.parametrize("adopt_branch", ["yes", "no"])
def test_insert_condition_into_chain_puts_adopted_on_a_branch(
    kitchen: dict, adopt_branch: str
) -> None:
    delay = _key_of(kitchen, "delay")
    kids_before = [c["key"] for c in children_of(kitchen, delay)]
    new = _mk_branching(kitchen, "condition")
    report = insert_step(kitchen, new, parent_key=delay, adopt_branch=adopt_branch)
    assert report["adopted"] == kids_before
    for kid in kids_before:
        moved = find_step(kitchen, kid)
        assert moved["parent_key"] == new["key"]
        assert moved["parent_yes_no"] == moved["parent_condition"] == adopt_branch
    assert new["parent_yes_no"] == ""
    assert validate_payload(kitchen) == []


def test_insert_goal_into_chain_puts_adopted_on_a_branch(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    new = _mk_branching(kitchen, "goal")
    report = insert_step(kitchen, new, parent_key=delay, adopt_branch="no")
    assert report["adopted"] == ["s15_condition"]
    assert find_step(kitchen, "s15_condition")["parent_yes_no"] == "no"
    assert validate_payload(kitchen) == []


def test_insert_condition_at_root_puts_old_root_on_a_branch(kitchen: dict) -> None:
    new = _mk_branching(kitchen, "condition")
    insert_step(kitchen, new, parent_key=None, adopt_branch="yes")
    old_root = find_step(kitchen, "s00_initialize_variable")
    assert (old_root["parent_key"], old_root["parent_yes_no"]) == (new["key"], "yes")
    graph = [p for p in validate_payload(kitchen) if "initialize_variable" not in p]
    assert graph == []


@pytest.mark.parametrize("step_type", ["condition", "goal"])
def test_insert_condition_that_would_adopt_needs_a_branch(
    kitchen: dict, step_type: str
) -> None:
    delay = _key_of(kitchen, "delay")
    with pytest.raises(PlanError) as e:
        insert_step(kitchen, _mk_branching(kitchen, step_type), parent_key=delay)
    assert str(e.value) == (
        f"a new {step_type} would adopt s15_condition, and they need a branch: "
        "pass --adopt-branch yes or --adopt-branch no to say which branch they "
        "continue on, or --leaf to leave them where they are"
    )
    assert find_step(kitchen, "s15_condition")["parent_key"] == delay


def test_insert_condition_as_a_leaf_needs_no_adopt_branch(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    new = _mk_branching(kitchen, "condition")
    report = insert_step(kitchen, new, parent_key=delay, adopt_children=False)
    assert report["adopted"] == []
    assert find_step(kitchen, "s15_condition")["parent_key"] == delay


def test_insert_condition_with_nothing_to_adopt_needs_no_adopt_branch(
    kitchen: dict,
) -> None:
    leaf = max(kitchen["steps"], key=lambda s: s["order"])["key"]
    report = insert_step(kitchen, _mk_branching(kitchen, "condition"), leaf)
    assert report["adopted"] == []


@pytest.mark.parametrize("parent_type", ["condition", "goal"])
def test_insert_under_condition_without_branch_refuses(
    kitchen: dict, parent_type: str
) -> None:
    parent = _key_of(kitchen, parent_type)
    with pytest.raises(PlanError) as e:
        insert_step(kitchen, _mk_stop(kitchen), parent_key=parent)
    assert str(e.value) == (
        f"'{parent}' is a {parent_type}: pass --branch yes or --branch no to say "
        "which branch the new step goes on"
    )


@pytest.mark.parametrize(
    "new_type, placement, message",
    [
        (
            "stop_execution",
            {"adopt_branch": "yes"},
            "--adopt-branch only applies when the new step is a condition or goal",
        ),
        (
            "condition",
            {"adopt_branch": "no", "adopt_children": False},
            "--adopt-branch and --leaf can't be used together",
        ),
        (
            "condition",
            {"adopt_branch": "maybe"},
            "adopt_branch must be 'yes' or 'no', got 'maybe'",
        ),
    ],
)
def test_insert_adopt_branch_misuse_refuses(
    kitchen: dict, new_type: str, placement: dict, message: str
) -> None:
    delay = _key_of(kitchen, "delay")
    if new_type == "stop_execution":
        new = _mk_stop(kitchen)
    else:
        new = _mk_branching(kitchen, new_type)
    with pytest.raises(PlanError) as e:
        insert_step(kitchen, new, parent_key=delay, **placement)
    assert str(e.value) == message


def _steps_add_dry_run(monkeypatch, kitchen: dict, *flags: str):
    """`steps add --dry-run` of a condition under the kitchen sink's delay."""
    new = _mk_branching(kitchen, "condition")
    monkeypatch.setattr(auto_tools, "check_step_spec", lambda *a: [])
    monkeypatch.setattr(auto_tools, "build_wire_step", lambda *a: new)

    def patch_steps(_api, mutate, execute):
        report = mutate(kitchen, {})
        return {
            "revision_before": 1,
            "report": report,
            "payload": kitchen,
            "validation_problems": validate_payload(kitchen),
        }

    monkeypatch.setattr(auto_tools, "patch_steps", patch_steps)
    spec = {"step_type": "condition", "step_condition": new["step_condition"]}
    argv = ["automations", "steps", "add", "a", "--parent", _key_of(kitchen, "delay")]
    return CliRunner().invoke(
        cli.app, [*argv, *flags, "--dry-run"], input=json.dumps(spec)
    )


def test_steps_add_condition_without_adopt_branch_is_refused(
    monkeypatch, kitchen: dict
) -> None:
    result = _steps_add_dry_run(monkeypatch, kitchen)
    assert result.exit_code != 0
    assert "--adopt-branch yes or --adopt-branch no" in result.stderr
    assert "--leaf" in result.stderr


def test_steps_add_condition_with_adopt_branch_validates(
    monkeypatch, kitchen: dict
) -> None:
    result = _steps_add_dry_run(monkeypatch, kitchen, "--adopt-branch", "no")
    assert result.exit_code == 0, result.output
    assert "validated" in result.stdout
    assert find_step(kitchen, "s15_condition")["parent_yes_no"] == "no"


def test_insert_branch_under_non_condition_refuses(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    with pytest.raises(PlanError, match="condition or goal"):
        insert_step(kitchen, _mk_stop(kitchen), parent_key=delay, branch="yes")


def test_insert_root(kitchen: dict) -> None:
    old_root = next(s for s in kitchen["steps"] if s["parent_key"] is None)
    new = _mk_stop(kitchen)
    insert_step(kitchen, new, parent_key=None)
    assert new["parent_key"] is None
    assert old_root["parent_key"] == new["key"]
    assert new["order"] == 0
    # NB: a stop_execution root is graph-valid but init-var placement now
    # fails — initialize_variable steps must lead the automation.
    problems = validate_payload(kitchen)
    assert problems == [
        "initialize_variable steps must all be at the front of the "
        "automation, before every other step (server 400s otherwise)"
    ]


def test_edit_step_merges_and_reports(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    changes = edit_step(kitchen, delay, {"user_description": "note"})
    assert "user_description" in changes
    assert find_step(kitchen, delay)["user_description"] == "note"


def test_edit_step_key_and_type_frozen(kitchen: dict) -> None:
    delay = _key_of(kitchen, "delay")
    with pytest.raises(PlanError, match="cannot be changed"):
        edit_step(kitchen, delay, {"key": "renamed"})
    with pytest.raises(PlanError, match="cannot be changed"):
        edit_step(kitchen, delay, {"type": "condition"})


def test_validator_flags_goto_to_initialize_variable(kitchen: dict) -> None:
    init = _key_of(kitchen, "initialize_variable")
    goto = _mk_stop(kitchen)
    goto["type"] = "go_to_automation_step"
    del goto["action_stop_execution"]
    goto["action_go_to_automation_step"] = {"step_key": init}
    leaf = max(kitchen["steps"], key=lambda s: s["order"])
    insert_step(kitchen, goto, parent_key=leaf["key"], adopt_children=False)
    problems = validate_payload(kitchen)
    assert any("initialize_variable" in p and "go_to" in p for p in problems)


# ---------------------------------------------------------------------------
# Loops: the body hangs off the loop, its next_or_finish closes it, and the
# steps after the loop hang off the next_or_finish.
# ---------------------------------------------------------------------------


@pytest.fixture()
def loops() -> dict:
    """s04_loop: body s05_condition (merged, empty no branch), closed by
    s08_next_or_finish; then s09_loop: body s10_delay, closed by
    s11_next_or_finish, then s12_delay."""
    return live_to_payload(load_fixture("automations/loops.raw.json"))


def test_insert_under_a_loop_heads_the_body(loops: dict) -> None:
    new = _mk_stop(loops)
    report = insert_step(loops, new, parent_key="s04_loop")
    assert report["adopted"] == ["s05_condition"]
    assert find_step(loops, "s05_condition")["parent_key"] == new["key"]
    assert find_step(loops, "s08_next_or_finish")["parent_key"] == "s04_loop"
    assert validate_payload(loops) == []


def test_insert_under_a_branch_group_leaves_its_merge() -> None:
    branching = live_to_payload(load_fixture("automations/branching_test.raw.json"))
    new = _mk_stop(branching)
    report = insert_step(branching, new, parent_key="s13_branch")
    assert "s14_merge_branches" not in report["adopted"]
    assert find_step(branching, "s14_merge_branches")["parent_key"] == "s13_branch"
    assert validate_payload(branching) == []


def test_insert_under_next_or_finish_goes_right_after_the_loop(loops: dict) -> None:
    new = _mk_stop(loops)
    report = insert_step(loops, new, parent_key="s08_next_or_finish")
    assert report["adopted"] == ["s09_loop"]
    assert new["parent_key"] == "s08_next_or_finish"
    assert validate_payload(loops) == []


def test_remove_loop_with_steps_under_it_refuses(loops: dict) -> None:
    with pytest.raises(PlanError) as e:
        remove_step(loops, "s09_loop")
    assert str(e.value) == (
        "'s09_loop' is a loop with steps under it (s10_delay); removing it "
        "alone would leave its next_or_finish without a loop. Remove its body first, or pass cascade=True to delete "
        "the loop with its body and everything after it."
    )


def test_remove_loop_with_cascade_takes_what_follows(loops: dict) -> None:
    report = remove_step(loops, "s09_loop", cascade=True)
    assert report["removed"] == [
        "s09_loop",
        "s10_delay",
        "s11_next_or_finish",
        "s12_delay",
    ]
    assert validate_payload(loops) == []


@pytest.mark.parametrize("cascade", [False, True])
def test_remove_next_or_finish_refuses(loops: dict, cascade: bool) -> None:
    with pytest.raises(PlanError) as e:
        remove_step(loops, "s11_next_or_finish", cascade=cascade)
    assert str(e.value) == (
        "'s11_next_or_finish' closes loop 's09_loop' and can't be removed on its "
        "own. Remove the loop instead."
    )


def test_remove_only_body_step_leaves_an_empty_body(loops: dict) -> None:
    remove_step(loops, "s10_delay")
    assert [c["key"] for c in children_of(loops, "s09_loop")] == ["s11_next_or_finish"]
    assert validate_payload(loops) == []


@pytest.fixture()
def nested() -> dict:
    """Built in Kizen's builder: s04_loop around s05_loop, whose body is the
    merged s06_condition with s07_update_variable on no and s09_exit_loop
    (targeting s04_loop) on yes."""
    return live_to_payload(load_fixture("automations/nested_loops.raw.json"))


def _add_exit_loop(payload: dict, spec: dict, parent: str, **placement) -> dict:
    from kizen_builder.tools.automations import build_wire_step

    wire = build_wire_step(spec, payload, None)
    insert_step(payload, wire, parent_key=parent, **placement)
    resolve_exit_loop_targets(payload["steps"])
    return find_step(payload, wire["key"])


def test_steps_add_exit_loop_as_a_leaf_ends_the_innermost_loop(nested: dict) -> None:
    added = _add_exit_loop(
        nested, {"step_type": "exit_loop"}, "s07_update_variable", adopt_children=False
    )
    assert added["prefix"] == "step"
    assert added["action_exit_loop"] == {"step": "s05_loop"}
    assert validate_payload(nested) == []


def test_steps_add_exit_loop_names_an_outer_loop(nested: dict) -> None:
    spec = {"step_type": "exit_loop", "action_exit_loop": {"loop_to_exit": "s04_loop"}}
    added = _add_exit_loop(nested, spec, "s07_update_variable", adopt_children=False)
    assert added["action_exit_loop"] == {"step": "s04_loop"}
    assert validate_payload(nested) == []


def test_steps_add_exit_loop_that_would_adopt_is_refused(nested: dict) -> None:
    with pytest.raises(PlanError) as e:
        _add_exit_loop(nested, {"step_type": "exit_loop"}, "s06_condition", branch="no")
    assert str(e.value) == (
        "an exit_loop ends the loop, so steps after it never run; add it with "
        "--leaf (it would adopt s07_update_variable)"
    )


def test_steps_add_under_an_exit_loop_is_refused(nested: dict) -> None:
    with pytest.raises(PlanError) as e:
        insert_step(nested, _mk_stop(nested), parent_key="s09_exit_loop")
    assert str(e.value) == (
        "'s09_exit_loop' is an exit_loop: an exit_loop ends the loop, so steps "
        "after it never run"
    )


# `steps add` of a loop: the loop, its next_or_finish and its item variable.


def _loop_spec(array: str) -> dict:
    return {"step_type": "loop", "step_loop": {"array_variable": array}}


def _chain() -> dict:
    """arr (String array of three), seen (String), then stops a → b."""
    from kizen_builder.tools.automations import build_wire_step

    payload: dict = {"name": "Chain", "api_name": "chain", "type": "global"}
    payload.update(steps=[], triggers=[])
    specs = [
        {
            "key": "arr",
            "step_type": "initialize_variable",
            "action_initialize_variable": {
                "variable": {"name": "arr", "data_type": "string", "is_array": True},
                "sources": [
                    {
                        "source_type": "static",
                        "source_subtype": "string",
                        "value": ["x", "y", "z"],
                    }
                ],
                "array_aggregation_mode": "add_all",
            },
        },
        {
            "key": "seen",
            "step_type": "initialize_variable",
            "action_initialize_variable": {
                "variable": {"name": "seen", "data_type": "string"},
                "sources": [],
            },
        },
        {"key": "a", "step_type": "stop_execution", "action_stop_execution": {}},
        {"key": "b", "step_type": "stop_execution", "action_stop_execution": {}},
    ]
    parent = None
    for spec in specs:
        insert_step(payload, build_wire_step(spec, payload, None), parent)
        parent = spec["key"]
    return payload


def _add_loop(payload: dict, array: str, parent: str, **placement) -> dict:
    from kizen_builder.tools.automations import build_wire_loop
    from kizen_builder.tools.steps import insert_loop

    target = "object_with_workflow" if payload["type"] == "record_based" else None
    loop, closer, item = build_wire_loop(_loop_spec(array), payload, target)
    return insert_loop(payload, loop, closer, item, parent, **placement)


def _chain_keys(payload: dict) -> list[str]:
    return [s["key"] for s in sorted(payload["steps"], key=lambda s: s["order"])]


def _variables_first(payload: dict) -> bool:
    types = [s["type"] for s in sorted(payload["steps"], key=lambda s: s["order"])]
    n = types.count("initialize_variable")
    return set(types[:n]) == {"initialize_variable"}


def test_steps_add_loop_mid_chain_follows_with_the_old_children() -> None:
    payload = _chain()
    report = _add_loop(payload, "arr", "a")
    loop, closer = report["key"], report["closer"]
    item = report["item_variable"]
    assert item["name"] == "arr_item"
    assert report["adopted"] == ["b"]
    assert _chain_keys(payload) == ["arr", "seen", item["key"], "a", loop, closer, "b"]
    assert find_step(payload, "b")["parent_key"] == closer
    assert find_step(payload, closer)["parent_key"] == loop
    assert find_step(payload, loop)["step_loop"]["item_variable"] == "arr_item"
    assert find_step(payload, loop)["description"] == "For each item in 'arr'"
    assert find_step(payload, closer)["description"] == (
        "Next item or finish loop and continue"
    )
    item_step = find_step(payload, item["key"])
    assert item_step["description"] == "Item Reference Variable"
    assert item_step["action_initialize_variable"]["sources"] == []
    variable = item_step["action_initialize_variable"]["variable"]
    assert (variable["data_type"], variable["is_array"]) == ("string", False)
    assert "data_subtype" not in variable
    assert _variables_first(payload)
    assert validate_payload(payload) == []


def test_steps_add_loop_under_the_last_variable_step() -> None:
    payload = _chain()
    report = _add_loop(payload, "arr", "seen")
    item, loop = report["item_variable"]["key"], report["key"]
    assert report["adopted"] == ["a"]
    assert _chain_keys(payload) == [
        "arr",
        "seen",
        item,
        loop,
        report["closer"],
        "a",
        "b",
    ]
    assert find_step(payload, loop)["parent_key"] == item
    assert find_step(payload, item)["parent_key"] == "seen"
    assert validate_payload(payload) == []


def test_steps_add_loop_as_a_leaf() -> None:
    payload = _chain()
    report = _add_loop(payload, "arr", "b", adopt_children=False)
    assert report["adopted"] == []
    assert find_step(payload, report["key"])["parent_key"] == "b"
    assert children_of(payload, report["closer"]) == []
    assert validate_payload(payload) == []


def test_steps_add_loop_in_a_condition_branch(loops: dict) -> None:
    report = _add_loop(loops, "arr1", "s05_condition", branch="yes")
    loop = find_step(loops, report["key"])
    assert (loop["parent_key"], loop["parent_yes_no"]) == ("s05_condition", "yes")
    assert report["adopted"] == ["s06_delay"]
    moved = find_step(loops, "s06_delay")
    assert (moved["parent_key"], moved["parent_yes_no"]) == (report["closer"], "")
    assert report["item_variable"]["name"] == "arr1_item_2"
    assert _variables_first(loops)
    assert validate_payload(loops) == []


def test_steps_add_loop_over_records_copies_the_subtype() -> None:
    payload = live_to_payload(load_fixture("automations/new_features_loops.raw.json"))
    report = _add_loop(payload, "array_var_obj", "s08_file_content_extraction")
    assert report["item_variable"]["name"] == "array_var_obj_item_2"
    variable = find_step(payload, report["item_variable"]["key"])[
        "action_initialize_variable"
    ]["variable"]
    assert variable["data_type"] == "entity"
    assert variable["data_subtype"] == "8c3f0149-6915-4370-940f-2e61848d6842"
    assert find_step(payload, "s09_loop")["parent_key"] == report["closer"]
    assert _variables_first(payload)
    assert validate_payload(payload) == []


def test_steps_add_loop_refuses_an_item_variable(loops: dict) -> None:
    from kizen_builder.tools.automations import build_wire_loop

    before = [dict(s) for s in loops["steps"]]
    spec = _loop_spec("arr0")
    spec["step_loop"]["item_variable"] = "mine"
    with pytest.raises(PlanError) as e:
        build_wire_loop(spec, loops, None)
    assert str(e.value) == (
        "step_loop.item_variable can't be set in 'steps add': the item variable "
        "is created automatically, named 'arr0_item'. Remove it from the spec."
    )
    assert loops["steps"] == before


def test_steps_add_loop_takes_the_next_free_item_name() -> None:
    payload = _chain()
    first = _add_loop(payload, "arr", "a")
    second = _add_loop(payload, "arr", first["closer"])
    assert first["item_variable"]["name"] == "arr_item"
    assert second["item_variable"]["name"] == "arr_item_2"
    assert find_step(payload, "b")["parent_key"] == second["closer"]
    assert validate_payload(payload) == []


def test_steps_add_loop_over_an_undeclared_array_creates_no_item() -> None:
    from kizen_builder.tools.automations import build_wire_loop

    payload = _chain()
    *_, item = build_wire_loop(_loop_spec("nope"), payload, None)
    assert item is None
    report = _add_loop(payload, "nope", "a")
    assert report["item_variable"] is None
    assert validate_payload(payload) == [
        f"loop '{report['key']}' iterates 'nope', which is not an array "
        "variable of records, strings or UUIDs (server 400s otherwise)"
    ]


def test_steps_add_loop_over_the_outer_loops_array_is_refused(loops: dict) -> None:
    report = _add_loop(loops, "arr0", "s04_loop")
    assert any(
        f"loop '{report['key']}' iterates 'arr0', which loop 's04_loop' around it" in p
        for p in validate_payload(loops)
    )


def test_steps_add_refuses_a_lone_next_or_finish(loops: dict) -> None:
    from kizen_builder.tools.automations import build_wire_step

    with pytest.raises(PlanError) as e:
        build_wire_step({"step_type": "next_or_finish"}, loops, "object_with_workflow")
    assert str(e.value) == (
        "a next_or_finish can't be added on its own; 'steps add' of a loop adds "
        "the loop's next_or_finish with it."
    )


def test_remove_empty_loop_takes_its_closer() -> None:
    payload = _chain()
    report = _add_loop(payload, "arr", "a")
    item = report["item_variable"]["key"]
    removed = remove_step(payload, report["key"])
    assert removed["removed"] == sorted([report["key"], report["closer"]])
    assert removed["reparented"] == [("b", "a")]
    assert _chain_keys(payload) == ["arr", "seen", item, "a", "b"]
    assert validate_payload(payload) == []


def test_remove_empty_loop_in_a_branch_keeps_the_branch(loops: dict) -> None:
    report = _add_loop(loops, "arr1", "s05_condition", branch="yes")
    remove_step(loops, report["key"])
    moved = find_step(loops, "s06_delay")
    assert (moved["parent_key"], moved["parent_yes_no"]) == ("s05_condition", "yes")
    assert validate_payload(loops) == []
