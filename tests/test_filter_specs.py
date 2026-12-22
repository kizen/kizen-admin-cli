"""JSON filter specs: from_spec compilation, normalization, CLI rendering."""

from __future__ import annotations

import copy
from datetime import date

import pytest

from kizen_builder.filtering import (
    Field,
    VariableReferenceError,
    as_filter_config,
    field_type_ops,
    filter_context,
    from_spec,
    get_cx_obj_id,
    normalize_filter_config,
    render_search_filters,
)
from tests.conftest import load_fixture
from tests.filter_stub import StubClient


def _clauses(spec, obj="policies_policy"):
    groups = render_search_filters(spec, obj, client=StubClient())
    return [c for g in groups for c in g["filters"]]


def test_spec_condition_compiles_and_resolves():
    (clause,) = _clauses({"all": [{"field": "fdropdown", "op": "=", "value": "dd1"}]})
    assert clause["type"] == "fields_v2"
    assert clause["field"].startswith('"custom"::')
    # option label resolved to its uuid
    assert clause["value"] == "82cd3986-8f04-4de3-acde-9c7f96aa73de"


def test_spec_nested_groups():
    groups = render_search_filters(
        {
            "all": [
                {"field": "ftext", "op": "contains", "value": "x"},
                {
                    "any": [
                        {"field": "finteger", "op": ">", "value": 5},
                        {"field": "finteger", "op": "is_blank"},
                    ]
                },
            ]
        },
        "policies_policy",
        client=StubClient(),
    )
    assert len(groups) == 2
    assert groups[0]["and"] is True
    assert groups[1]["and"] is False


def test_spec_no_value_op_rejects_value():
    with pytest.raises(ValueError, match='takes no "value"'):
        from_spec({"field": "ftext", "op": "is_blank", "value": True})


def test_spec_list_op_requires_list():
    with pytest.raises(ValueError, match="requires a list"):
        from_spec({"field": "fdropdown", "op": "is_any_of", "value": "dd1"})


def test_spec_unknown_op_lists_valid_ops():
    with pytest.raises(ValueError, match="Valid ops:"):
        from_spec({"field": "ftext", "op": "regex", "value": "x"})


def test_spec_group_must_be_only_key():
    with pytest.raises(ValueError, match="exactly"):
        from_spec({"all": [], "any": []})


def test_spec_ui_unsupported_condition_rejected():
    """UI-supportability validation still applies to spec-built filters."""
    with pytest.raises(ValueError, match="does not support"):
        _clauses({"all": [{"field": "flongtext", "op": "contains", "value": "x"}]})


def test_raw_query_passes_through():
    raw = {
        "and": True,
        "query": [
            {
                "and": True,
                "filters": [
                    {
                        "type": "fields",
                        "field": "name",
                        "condition": "=",
                        "value": "x",
                        "subtype": "non_custom",
                    }
                ],
            }
        ],
    }
    groups = render_search_filters(raw, "policies_policy", client=StubClient())
    assert groups[0]["filters"][0]["field"] == "name"
    assert groups[0]["id"] == "query-0"  # normalization added the id


# ---------------------------------------------------------------------------
# normalize_filter_config
# ---------------------------------------------------------------------------


def test_normalize_assigns_missing_group_ids_and_keeps_existing():
    cfg = normalize_filter_config(
        {
            "query": [
                {"and": True, "filters": []},
                {"id": "query-custom", "and": False, "filters": []},
            ]
        }
    )
    assert [g["id"] for g in cfg["query"]] == ["query-0", "query-custom"]
    assert cfg["and"] is True
    assert cfg["invalid"] is False


def test_normalize_rejects_null_clause_value():
    with pytest.raises(ValueError, match="null"):
        normalize_filter_config(
            {"query": [{"filters": [{"condition": "is_blank", "value": None}]}]}
        )


def test_normalize_preserves_unknown_clause_keys():
    clause = {
        "type": "variable",
        "lhs_variable_name": "score",
        "condition": "<=",
        "rhs_value": "5",
        "view_model": [],
    }
    cfg = normalize_filter_config({"query": [{"filters": [clause]}]})
    assert cfg["query"][0]["filters"][0] == clause


def test_normalize_rejects_missing_query():
    with pytest.raises(ValueError, match='"query"'):
        normalize_filter_config({"and": True})


def test_field_type_ops_text():
    ops = field_type_ops("text")
    assert "contains" in ops
    assert "starts_with" in ops
    assert "is_any_of" not in ops  # not a text-field op
    assert "is_checked" not in ops  # checkbox-only, must not bleed into text


def test_field_type_ops_checkbox_gets_is_checked_alias():
    ops = field_type_ops("checkbox")
    assert ops == ["=", "is_checked", "not_checked"]


def test_field_type_ops_no_arg_lists_every_field_type():
    all_ops = field_type_ops()
    assert "text" in all_ops
    assert "dropdown" in all_ops
    assert all_ops["text"] == field_type_ops("text")


def test_field_type_ops_unknown_type_lists_valid_choices():
    with pytest.raises(ValueError, match="unknown field_type"):
        field_type_ops("bogus")


def test_field_type_ops_every_listed_op_actually_compiles():
    """Every op field_type_ops() advertises for a type must be usable in a
    real --filter spec against that type — the whole point of deriving this
    from the op tables instead of hand-maintaining a second list."""
    from tests.filter_stub import StubClient

    sample_values = {
        "=": "x",
        "!=": "x",
        "<": 1,
        "<=": 1,
        ">": 1,
        ">=": 1,
        "contains": "x",
        "not_contains": "x",
        "starts_with": "x",
        "ends_with": "x",
        "not_starts_with": "x",
        "not_ends_with": "x",
        "month_equals": 1,
        "is_any_of": ["dd1"],
        "not_any_of": ["dd1"],
        "has_any": ["dd1"],
        "between": [1, 2],
    }
    no_value_ops = {"is_blank", "not_blank", "is_me", "is_checked", "not_checked"}
    relative_date_ops = {
        "within_past",
        "within_future",
        "not_within_past",
        "not_within_future",
    }
    field_by_type = {
        "text": "ftext",
        "checkbox": "fcheckbox",
        "dropdown": "fdropdown",
        "date": "fdate",
        "datetime": "fdatetime",
    }
    for field_type, field in field_by_type.items():
        for op in field_type_ops(field_type):
            spec = {"field": field, "op": op}
            if op in relative_date_ops:
                spec["days"] = 1
            elif op not in no_value_ops:
                spec["value"] = sample_values[op]
            render_search_filters(
                {"all": [spec]}, "policies_policy", client=StubClient()
            )


# ---------------------------------------------------------------------------
# "variable": a field compared to an automation variable (condition steps)
#
# The expected clauses are the UI's own, from two automations built in the
# Kizen UI on 2026-10-14 (see the fixtures). Lookups are faked from the same
# objects.
# ---------------------------------------------------------------------------

_ENCOUNTERS = "98649f6d-b809-4c9a-980d-8ee54708a8a6"
_CONDITIONS = "76572554-4933-4b8b-b66a-f38fdc986953"
_PIPELINE = "8c3f0149-6915-4370-940f-2e61848d6842"
_BRANCHES = "95ca0064-bcf7-44bb-9e5c-b350a3847278"


def _field(name, field_id, field_type, is_default=False, related_object=None):
    relation = {"fetch_url": "standard", "related_object": related_object}
    return {
        "name": name,
        "id": field_id,
        "field_type": field_type,
        "is_default": is_default,
        "options": [],
        "relation": relation if related_object else None,
    }


class _CapturedSchema:
    OBJECTS = {
        _ENCOUNTERS: {
            "name": "encounters",
            "object_type": "standard",
            "fetch_url": "standard",
        },
        _PIPELINE: {
            "name": "object_with_workflow",
            "object_type": "pipeline",
            "fetch_url": "pipeline",
        },
        _CONDITIONS: {
            "name": "conditions",
            "object_type": "standard",
            "description": (
                "Represents a clinical condition, problem, or diagnosis "
                "associated with a patient. Maps to FHIR R4 Condition resource."
            ),
            "entity_name": "Condition",
            "object_name": "Conditions",
        },
        _BRANCHES: {
            "name": "branches",
            "object_type": "standard",
            "description": None,
            "entity_name": "Branch",
            "object_name": "Branches",
        },
    }
    FIELDS = {
        _ENCOUNTERS: [
            _field(
                "encounter_class", "4e83924c-3c21-450b-8bbc-5e99d72f5501", "dropdown"
            ),
            _field(
                "special_arrangements",
                "e70a46ea-dac6-4e75-8896-0c8ce972ea95",
                "checkboxes",
            ),
            _field(
                "owner", "e5e01b14-47a2-4965-b424-cfff326863c6", "team_selector", True
            ),
            _field(
                "conditions",
                "ae78e103-ab10-47d5-9dbc-730c26ae4882",
                "relationship",
                related_object=_CONDITIONS,
            ),
            _field("notes", "8d1d5c2e-3f2a-4b55-9a59-0c6d2b7f2a10", "text"),
            _field("visit_date", "1b0c6f0e-2d4a-4f6b-8e1a-3c5d7e9f0a12", "date"),
        ],
        _PIPELINE: [
            _field(
                "related_branch_records",
                "558e8df0-eab1-4501-92c3-d5229404219c",
                "relationship",
                related_object=_BRANCHES,
            ),
        ],
    }

    def custom_object(self, ref):
        if ref in ("client_client", "contacts-object-id"):
            return {"id": "contacts-object-id", "name": ref, "fetch_url": "client"}
        for obj_id, obj in self.OBJECTS.items():
            if ref in (obj_id, obj["name"]):
                return {"id": obj_id, **obj}
        raise LookupError(ref)

    def get_field(self, obj, name):
        if obj in ("client_client", "contacts-object-id") and name == "tags":
            return {"id": "f6a89dd0-7e37-42fb-92f6-eef59ddade10", "name": "tags"}
        obj_id = self.custom_object(obj)["id"]
        return next(
            (f for f in self.FIELDS[obj_id] if name in (f["name"], f["id"])), None
        )


def _captured(path):
    raw = load_fixture(f"automations/{path}")
    (step,) = [s for s in raw["steps"] if s["step_type"] == "condition"]
    variables = {
        s["action_initialize_variable"]["variable"]["name"]: {
            "data_type": s["action_initialize_variable"]["variable"]["data_type"],
            "is_array": s["action_initialize_variable"]["variable"]["is_array"],
            "data_subtype": (
                s["action_initialize_variable"]["variable"]["data_subtype"] or {}
            ).get("id"),
        }
        for s in raw["steps"]
        if s["step_type"] == "initialize_variable"
    }
    clauses = step["step_condition"]["filter_config"]["query"][0]["filters"]
    return [_wire(c) for c in clauses], variables


def _compile(spec, obj, variables):
    with filter_context(obj, client=_CapturedSchema()):
        (clause,) = as_filter_config(from_spec({"all": [spec]}, variables))["query"][0][
            "filters"
        ]
    return clause


def test_variable_clauses_match_the_ui_capture():
    expected, variables = _captured("condition_variable_rhs.raw.json")
    specs = [
        {"field": "encounter_class", "op": "is_any_of", "variable": "zz_strings"},
        {"field": "special_arrangements", "op": "not_any_of", "variable": "zz_uuids"},
        {"field": "owner", "op": "is_any_of", "variable": "zz_uuids"},
        {"field": "conditions", "op": "is_any_of", "variable": "zz_conditions"},
        {"field": "owner", "op": "not_any_of", "variable": "zz_member"},
    ]
    for spec, clause in zip(specs, expected, strict=True):
        assert _compile(spec, _ENCOUNTERS, variables) == clause


def test_variable_clause_on_a_pipeline_object_matches_the_ui_capture():
    (expected,), variables = _captured("condition_variable_rhs_pipeline.raw.json")
    spec = {
        "field": "related_branch_records",
        "op": "is_any_of",
        "variable": "branches",
    }
    assert _compile(spec, _PIPELINE, variables) == expected


def test_variable_needs_the_declarations_only_a_condition_step_passes():
    with pytest.raises(ValueError) as e:
        from_spec({"field": "fdropdown", "op": "is_any_of", "variable": "allowed"})
    assert str(e.value) == (
        '"variable", "variable_value", "record_variable" and '
        '"record_variable_field" use automation variables and only work in a '
        "condition, search_records or find_single_record step's filter_config"
    )
    with pytest.raises(ValueError, match="only work in a condition, search_records"):
        render_search_filters(
            {"all": [{"field": "fdropdown", "op": "is_any_of", "variable": "x"}]},
            "policies_policy",
            client=StubClient(),
        )


def test_variable_and_value_are_exclusive():
    with pytest.raises(ValueError) as e:
        from_spec(
            {"field": "f", "op": "is_any_of", "value": ["a"], "variable": "v"},
            variables={},
        )
    assert str(e.value) == (
        'a condition takes one of "value", "variable" or "record_variable_field"'
    )


def test_variable_takes_only_the_variable_ops():
    with pytest.raises(ValueError, match="is_any_of, not_any_of, =, contains"):
        from_spec({"field": "f", "op": "!=", "variable": "v"}, variables={})


_STRINGS = {"strs": {"data_type": "string", "is_array": True}}


@pytest.mark.parametrize(
    ("spec", "variables", "message"),
    [
        (
            {"field": "encounter_class", "op": "is_any_of", "variable": "nope"},
            _STRINGS,
            "variable 'nope' isn't declared in this automation (declared arrays: strs)",
        ),
        (
            {"field": "encounter_class", "op": "is_any_of", "variable": "nope"},
            {"one": {"data_type": "string", "is_array": False}},
            "variable 'nope' isn't declared in this automation (declared arrays: none)",
        ),
        (
            {"field": "encounter_class", "op": "is_any_of", "variable": "one"},
            {"one": {"data_type": "string", "is_array": False}},
            "variable 'one' isn't an array — comparing a field to a variable needs "
            "an array variable",
        ),
        (
            {"field": "encounter_class", "op": "is_any_of", "variable": "nums"},
            {"nums": {"data_type": "number", "is_array": True}},
            "field 'encounter_class' (dropdown) can't be compared to a number array "
            "variable",
        ),
        (
            {"field": "conditions", "op": "is_any_of", "variable": "recs"},
            {
                "recs": {
                    "data_type": "entity",
                    "is_array": True,
                    "data_subtype": _BRANCHES,
                }
            },
            "field 'conditions' (relationship) can't be compared to an entity "
            "(branches) array variable",
        ),
        (
            {"field": "conditions", "op": "is_any_of", "variable": "recs"},
            {"recs": {"data_type": "entity", "is_array": True}},
            "field 'conditions' (relationship) can't be compared to an entity "
            "array variable",
        ),
        (
            {"field": "visit_date", "op": "is_any_of", "variable": "strs"},
            _STRINGS,
            "field 'visit_date' (date) can't be compared to a variable. Field types "
            "that can: checkboxes, dropdown, email, relationship, team_selector, text",
        ),
        (
            {"field": "notes", "op": "is_any_of", "variable": "strs"},
            _STRINGS,
            "op 'is_any_of' can't compare field 'notes' (text) to a variable. Use "
            "one of: =, contains",
        ),
        (
            {"field": "encounter_class", "op": "=", "variable": "strs"},
            _STRINGS,
            "op '=' can't compare field 'encounter_class' (dropdown) to a variable. "
            "Use one of: is_any_of, not_any_of",
        ),
        (
            {"field": "notes", "op": "=", "variable": "strs"},
            _STRINGS,
            "field 'notes' (text) can't be compared to a string array variable; it "
            "takes a single string variable",
        ),
        (
            {"field": "notes", "op": "contains", "variable": "n"},
            {"n": {"data_type": "number", "is_array": False}},
            "field 'notes' (text) can't be compared to a number variable; it takes "
            "a single string variable",
        ),
    ],
)
def test_variable_declaration_errors(spec, variables, message):
    with pytest.raises(VariableReferenceError) as e:
        _compile(spec, _ENCOUNTERS, variables)
    assert str(e.value) == message


# ---------------------------------------------------------------------------
# The pipeline stage field's own ops: time_in_stage, entered_stage, left_stage
# ---------------------------------------------------------------------------

_STAGE_1 = "a82570ce-c4e4-4548-bbb7-8b77f94bbb9a"


def _dsl_clause(expr):
    with filter_context("policies_policy", client=StubClient()):
        return expr.as_dict()


@pytest.mark.parametrize(
    ("spec", "expr"),
    [
        (
            {"op": "time_in_stage", "value": "Stage 1", "more_than": 14},
            Field("stage").time_in_stage("Stage 1", more_than=14, units="days"),
        ),
        (
            {
                "op": "time_in_stage",
                "value": _STAGE_1,
                "less_than": 0,
                "units": "hours",
            },
            Field("stage").time_in_stage(_STAGE_1, less_than=0, units="hours"),
        ),
        (
            {"op": "entered_stage", "value": "stage 1", "earlier_than": "2026-07-14"},
            Field("stage").entered_stage("Stage 1", earlier_than=date(2026, 7, 14)),
        ),
        (
            {"op": "left_stage", "value": "Stage 1", "later_than_or_on": "2026-10-30"},
            Field("stage").left_stage("Stage 1", later_than_or_on=date(2026, 10, 30)),
        ),
    ],
)
def test_stage_op_compiles_to_the_dsl_clause(spec, expr):
    spec = {"field": "stage", **spec}
    expected = _dsl_clause(expr)
    assert expected["value"] == _STAGE_1
    (clause,) = _clauses({"all": [spec]})
    assert clause == expected
    with filter_context("policies_policy", client=StubClient()):
        cfg = as_filter_config(from_spec({"all": [spec]}))
    assert cfg["query"][0]["filters"] == [expected]


def test_time_in_stage_clause_is_the_probed_wire_shape():
    (clause,) = _clauses(
        {
            "field": "stage",
            "op": "time_in_stage",
            "value": "Stage 1",
            "more_than": 4,
            "units": "days",
        }
    )
    assert clause == {
        "type": "fields_v2",
        "subtype": "non_custom",
        "field": "stage",
        "overwrite": {"type": "stage"},
        "condition": "time_in_stage",
        "value": _STAGE_1,
        "comparison_condition": ">",
        "comparison_value": "4",
        "comparison_type": "days",
    }


_ENTERED_ONE_OF = (
    "on, not_on, earlier_than, earlier_than_or_on, later_than, later_than_or_on"
)


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (
            {"op": "time_in_stage", "value": "Stage 1"},
            'op "time_in_stage" takes exactly one of: more_than, less_than',
        ),
        (
            {"op": "time_in_stage", "value": "Stage 1", "more_than": 1, "less_than": 2},
            'op "time_in_stage" takes exactly one of: more_than, less_than',
        ),
        (
            {"op": "entered_stage", "value": "Stage 1"},
            f'op "entered_stage" takes exactly one of: {_ENTERED_ONE_OF}',
        ),
        (
            {"op": "left_stage", "value": "Stage 1", "on": "2026-10-30", "not_on": "x"},
            f'op "left_stage" takes exactly one of: {_ENTERED_ONE_OF}',
        ),
        (
            {"op": "time_in_stage", "value": "Stage 1", "more_than": 1.5},
            'op "time_in_stage": more_than must be a whole number of days, hours '
            "or weeks, got 1.5",
        ),
        (
            {"op": "time_in_stage", "value": "Stage 1", "less_than": -1},
            'op "time_in_stage": less_than must be a whole number of days, hours '
            "or weeks, got -1",
        ),
        (
            {"op": "time_in_stage", "value": "Stage 1", "more_than": "5"},
            'op "time_in_stage": more_than must be a whole number of days, hours '
            'or weeks, got "5"',
        ),
        (
            {"op": "time_in_stage", "value": "Stage 1", "more_than": True},
            'op "time_in_stage": more_than must be a whole number of days, hours '
            "or weeks, got true",
        ),
        (
            {
                "op": "time_in_stage",
                "value": "Stage 1",
                "more_than": 1,
                "units": "months",
            },
            'op "time_in_stage": units must be one of days, hours, weeks, got "months"',
        ),
        (
            {"op": "entered_stage", "value": "Stage 1", "on": "10/30/2026"},
            'op "entered_stage": on must be a date as YYYY-MM-DD, got "10/30/2026"',
        ),
        (
            {"op": "entered_stage", "value": "Stage 1", "on": "2026-02-30"},
            'op "entered_stage": on must be a date as YYYY-MM-DD, got "2026-02-30"',
        ),
        (
            {"op": "left_stage", "value": "Stage 1", "later_than": "2026-10-30T00:00"},
            'op "left_stage": later_than must be a date as YYYY-MM-DD, '
            'got "2026-10-30T00:00"',
        ),
        (
            {"op": "time_in_stage", "value": ["Stage 1"], "more_than": 1},
            'op "time_in_stage" takes one stage in "value", not a list',
        ),
        (
            {"op": "entered_stage", "on": "2026-10-30"},
            'op "entered_stage" requires a "value"',
        ),
        (
            {
                "op": "entered_stage",
                "value": "Stage 1",
                "on": "2026-10-30",
                "units": "days",
            },
            "unknown keys in condition: ['units']",
        ),
        (
            {"op": "=", "value": "Stage 1", "more_than": 1},
            "unknown keys in condition: ['more_than']",
        ),
    ],
)
def test_stage_op_refusals(spec, message):
    with pytest.raises(ValueError) as e:
        from_spec({"field": "stage", **spec})
    assert str(e.value) == message


def test_stage_op_cannot_compare_to_a_variable():
    with pytest.raises(ValueError, match='can\'t compare to a "variable"'):
        from_spec(
            {"field": "stage", "op": "time_in_stage", "variable": "v", "more_than": 1},
            variables={},
        )


def test_stage_op_refused_off_the_stage_field():
    with pytest.raises(ValueError, match="does not support condition 'time_in_stage'"):
        _clauses(
            {
                "field": "fdropdown",
                "op": "time_in_stage",
                "value": "dd1",
                "more_than": 1,
            }
        )


class _NamedStub(StubClient):
    def custom_object(self, api_name):
        return {**super().custom_object(api_name), "name": "policies_policy"}

    def get_field(self, obj_id, name):
        if name == _STAGE_FIELD_ID:
            name = "stage"
        return super().get_field(obj_id, name)


_STAGE_FIELD_ID = "94de5e17-04f5-490d-9510-793e01d38ffa"


@pytest.mark.parametrize("field", ["stage", _STAGE_FIELD_ID])
@pytest.mark.parametrize(
    "spec",
    [
        {"op": "=", "value": "Stage 1"},
        {"op": "time_in_stage", "value": "Stage 1", "more_than": 1},
    ],
)
def test_stage_field_by_name_or_uuid_gets_the_stage_clause(field, spec):
    (by_field,) = render_search_filters(
        {"field": field, **spec}, "policies_policy", client=_NamedStub()
    )[0]["filters"]
    (by_name,) = _clauses({"field": "stage", **spec})
    assert by_field == by_name
    assert by_field["overwrite"] == {"type": "stage"}

    with pytest.raises(ValueError, match="'Stage 9' isn't a stage of"):
        render_search_filters(
            {"field": field, **spec, "value": "Stage 9"},
            "policies_policy",
            client=_NamedStub(),
        )


@pytest.mark.parametrize(
    "spec",
    [
        {"field": "stage", "op": "=", "value": "Stage 9"},
        {"field": "stage", "op": "is_any_of", "value": ["Stage 1", "Stage 9"]},
        {"field": "stage", "op": "time_in_stage", "value": "Stage 9", "more_than": 1},
        {"field": "stage", "op": "left_stage", "value": "Stage 9", "on": "2026-10-30"},
    ],
)
def test_unknown_stage_is_refused(spec):
    with pytest.raises(ValueError) as e:
        render_search_filters({"all": [spec]}, "policies_policy", client=_NamedStub())
    assert str(e.value) == (
        "stage 'Stage 9' isn't a stage of 'policies_policy'. Stages: Stage 1"
    )


def test_stage_uuid_from_another_object_is_refused():
    with pytest.raises(ValueError, match="isn't a stage of"):
        _clauses(
            {
                "field": "stage",
                "op": "=",
                "value": "8c3f0149-6915-4370-940f-2e61848d6842",
            }
        )


def test_stage_resolves_by_name_case_insensitively_or_by_uuid():
    by_name, by_uuid = _clauses(
        {
            "all": [
                {"field": "stage", "op": "=", "value": "STAGE 1"},
                {"field": "stage", "op": "!=", "value": _STAGE_1},
            ]
        }
    )
    assert by_name["value"] == by_uuid["value"] == _STAGE_1


def test_non_stage_options_still_pass_through():
    (clause,) = _clauses({"field": "fdropdown", "op": "=", "value": "not-an-option"})
    assert clause["value"] == "not-an-option"


def test_stage_ops_are_valid_spec_ops_but_not_a_field_type_row():
    from kizen_builder.filtering import VALID_SPEC_OPS

    assert {"time_in_stage", "entered_stage", "left_stage"} <= set(VALID_SPEC_OPS)
    for ops in field_type_ops().values():
        assert not {"time_in_stage", "entered_stage", "left_stage"} & set(ops)


def test_ui_built_stage_clauses_normalize_unchanged():
    raw = load_fixture("automations/stage_time_filter_config.json")
    assert normalize_filter_config(copy.deepcopy(raw)) == raw


# ---------------------------------------------------------------------------
# Literal rules against the UI's (automation steps)
#
# The expected clauses are the UI's own (see the fixtures), less the editor's
# card text and layout, which Kizen writes; the lookups are faked from the
# same objects.
# ---------------------------------------------------------------------------

_FIRST_NAMES = "ceed733b-9dd9-4bf9-8c52-8ba1ac41da45"
_ASSESSMENTS = "e8093798-e46c-4306-852f-d3be48c1dc3f"
_CLASSIFIED = "8fa0a1cb-8d96-4ec4-9bbf-7ace6dd5a574"
_PIPELINE_STAGE_1 = "7855ba7b-e9e9-46d1-9fbb-16fde74eb4bc"
_PIPELINE_STAGE_2 = "fe19470a-9e23-4be6-871a-f6ad10f244f6"


def _with_options(field, **options):
    return {**field, "options": [{"name": n, "id": i} for n, i in options.items()]}


class _LiteralRuleSchema(_CapturedSchema):
    OBJECTS = {
        **_CapturedSchema.OBJECTS,
        _FIRST_NAMES: {"name": "first_names", "object_type": "standard"},
        _ASSESSMENTS: {"name": "assessments", "object_type": "standard"},
        _CLASSIFIED: {"name": "classified", "object_type": "standard"},
    }
    FIELDS = {
        **_CapturedSchema.FIELDS,
        _FIRST_NAMES: [
            _field("patient_first_name", "107925a9-19f0-41b5-8f44-28badfa44e58", "text")
        ],
        _PIPELINE: [
            *_CapturedSchema.FIELDS[_PIPELINE],
            _field("created", "ab8db33d-19df-4587-9307-fadb7e67a1da", "datetime", True),
            _with_options(
                _field(
                    "stage", "dd7e1f05-351d-4b34-9953-478a3be82b79", "dropdown", True
                ),
                **{"Stage 1": _PIPELINE_STAGE_1, "Stage 2": _PIPELINE_STAGE_2},
            ),
        ],
        _ASSESSMENTS: [
            _field(
                "primary_assessment_area_record",
                "6347d056-19da-46e2-8720-cfd95dfaf96c",
                "relationship",
                related_object="afcf03d1-11bf-4aaf-8691-b9d34e75ee63",
            )
        ],
        _CLASSIFIED: [
            _with_options(
                _field(
                    "classification_schema_flag",
                    "1602aaf8-cf1e-40e5-bd21-6a1d24fd127e",
                    "dropdown",
                ),
                **{"Schema 1": "d632c602-f223-4506-802b-5b366fbcba26"},
            )
        ],
        "contacts-object-id": [
            _field("first_name", "0e7a8d55-4bd8-4b07-9d0e-1a1a8a1a1a1a", "text", True)
        ],
    }


def _laid_out(rule, obj, schema=None):
    """Compile one rule (a spec, or a callable building a DSL condition) the
    way the automation planner does."""
    with filter_context(obj, client=schema or _LiteralRuleSchema()):
        expr = rule() if callable(rule) else from_spec({"all": [rule]})
        (clause,) = as_filter_config(expr)["query"][0]["filters"]
    return clause


def _wire(clause):
    """A saved rule less the editor's card text and layout, which Kizen
    writes when the rule is saved."""
    return {k: v for k, v in clause.items() if k not in ("description", "view_model")}


_LITERAL_RULES = [
    ({"field": "patient_first_name", "op": "=", "value": "j"}, _FIRST_NAMES),
    ({"field": "created", "op": ">=", "value": "2026-06-01T04:00:00.000Z"}, _PIPELINE),
    ({"field": "primary_assessment_area_record", "op": "is_blank"}, _ASSESSMENTS),
    # The UI's unpadded date, passed through as written.
    (
        lambda: Field("stage").entered_stage("Stage 1", earlier_than="2026-7-14"),
        _PIPELINE,
    ),
    (lambda: Field("stage").time_in_stage("Stage 2", more_than=4), _PIPELINE),
    ({"field": "related_branch_records", "op": "not_blank"}, _PIPELINE),
    ({"field": "stage", "op": "=", "value": "Stage 1"}, _PIPELINE),
]


@pytest.mark.parametrize(
    ("rule", "obj", "captured"),
    [
        (rule, obj, captured["clause"])
        for (rule, obj), captured in zip(
            _LITERAL_RULES,
            load_fixture("automations/condition_literal_rules.json")["rules"],
            strict=True,
        )
    ],
    ids=[
        "text",
        "datetime",
        "is_blank",
        "entered_stage",
        "time_in_stage",
        "not_blank",
        "stage",
    ],
)
def test_literal_rules_match_the_ui_capture(rule, obj, captured):
    assert _laid_out(rule, obj) == _wire(captured)


def test_dropdown_rule_matches_the_ui_capture():
    raw = load_fixture("automations/update_variable_goto_branching.raw.json")
    (captured,) = [
        c
        for s in raw["steps"]
        if s["step_type"] == "condition"
        for g in s["step_condition"]["filter_config"]["query"]
        for c in g["filters"]
        if c["type"] == "fields_v2"
    ]
    spec = {"field": "classification_schema_flag", "op": "=", "value": "Schema 1"}
    assert _laid_out(spec, _CLASSIFIED) == _wire(captured)


@pytest.mark.parametrize(
    ("spec", "dsl"),
    [
        (
            {"op": "time_in_stage", "value": "Stage 2", "more_than": 4},
            lambda: Field("stage").time_in_stage("Stage 2", more_than=4),
        ),
        (
            {"op": "entered_stage", "value": "Stage 1", "earlier_than": "2026-07-14"},
            lambda: Field("stage").entered_stage("Stage 1", earlier_than="2026-07-14"),
        ),
        (
            {"op": "left_stage", "value": "Stage 1", "later_than_or_on": "2026-10-14"},
            lambda: Field("stage").left_stage("Stage 1", later_than_or_on="2026-10-14"),
        ),
    ],
    ids=["time_in_stage", "entered_stage", "left_stage"],
)
def test_stage_op_specs_compile_like_the_dsl(spec, dsl):
    assert _laid_out({"field": "stage", **spec}, _PIPELINE) == _laid_out(dsl, _PIPELINE)


# The "UI Capture" step's rules and the Contacts rules, saved in the editor
# (see the fixtures).

_RULE_KINDS = "cc7d418b-329b-4fd3-9324-c6673b6f34a8"
_CONTACTS = "9305ce04-f8c5-405c-a9fc-5eaa50dcb7ce"
_RELATED_REC = "2420676a-42c5-4ca8-8bda-56deeff34ec7"
_MEMBERS = [
    "beca2db6-6bb7-410d-b5a2-03320ded085a",
    "916dac1b-5640-4268-9324-06132f342488",
]


def _coded(field, **options):
    return {
        **field,
        "options": [{"code": c, "name": c, "id": i} for c, i in options.items()],
    }


class _RuleKindsSchema(_LiteralRuleSchema):
    OBJECTS = {
        **_LiteralRuleSchema.OBJECTS,
        _RULE_KINDS: {
            "name": "rule_kinds",
            "object_type": "pipeline",
            "fetch_url": "pipeline",
        },
    }
    FIELDS = {
        **_LiteralRuleSchema.FIELDS,
        _RULE_KINDS: [
            _coded(
                _field(
                    "rk_dropdown", "6f0f110a-2ff7-4bc4-abcd-a7343d022987", "dropdown"
                ),
                Alpha="b3446d7c-5ef3-4a4e-9945-06298946d76e",
                Gamma="1d333880-ef20-44fb-90bd-0bcdaf3abf02",
            ),
            _with_options(
                _field(
                    "stage", "28548924-eac7-452b-be16-c12a24ee35fb", "dropdown", True
                ),
                Open="d24dad28-e667-4507-978b-790785812c62",
            ),
            _field(
                "rk_rel",
                "b1561707-d434-47de-8320-7f7f70f8ccfc",
                "relationship",
                related_object="b2d4c620-f837-4451-bf9f-29376172338c",
            ),
            _coded(
                _field("rk_rating", "e87d12c5-00e4-4257-aba4-5cc94cd40c2d", "rating"),
                **{
                    "2": "3343c85e-4adf-3ff0-a99e-1fc9b251ce7d",
                    "3": "f5acfe25-f7ab-3a74-b655-0b3acf3d1d84",
                },
            ),
            _coded(
                _field(
                    "rk_checkboxes",
                    "232a4c40-9089-46d5-8dc1-28a2a75bdb3d",
                    "checkboxes",
                ),
                C1="0c8dbfda-e098-47e4-8560-9735d66569a0",
                C2="51182733-6ac3-427f-a46f-97e3fca674b2",
            ),
            _field(
                "owner", "0c706850-8f6c-4f14-8222-fcc8f4f3e633", "team_selector", True
            ),
            _field("rk_integer", "5e7ddf4a-5f0a-46f1-8d8b-e9b8fb597405", "integer"),
            _field("rk_decimal", "62bee8c0-9dd0-4988-92cc-0fdf60d5ffa7", "decimal"),
            _field(
                "rk_member", "d4fd668e-71be-4d35-ae7e-a4c33c694943", "team_selector"
            ),
            _field("rk_checkbox", "b36878da-0512-4e4b-b10a-e9aaa4843a01", "checkbox"),
            _coded(
                _field("rk_status", "9ccebea8-dab6-4ba8-ab84-6478f6b87e8e", "status"),
                Open="398a6aab-1ea7-48fb-8008-1a2535dcc3be",
            ),
            _coded(
                _field("rk_ynm", "5a7519ea-1f44-49ac-ba3c-5ecddd30aea7", "yesnomaybe"),
                Yes="887e1f91-af03-415e-baaf-eafffb81ae2c",
            ),
            _field("rk_text", "20ec6f12-3876-4281-a9d4-62ba71f592ca", "text"),
            _field("rk_date", "faee370e-9c3b-4405-bb15-9b3ddf5d7b3f", "date"),
            _field("rk_datetime", "7f5b4455-cac2-4f0e-b51e-2877c1689f63", "datetime"),
        ],
        _CONTACTS: [
            _field("email", "b80bcdf9-76ba-4f45-9258-35a9b2f4dede", "email", True),
            _field(
                "special_arrangements",
                "e70a46ea-dac6-4e75-8896-0c8ce972ea95",
                "checkboxes",
            ),
        ],
    }

    def custom_object(self, ref):
        if ref in ("client_client", _CONTACTS):
            return {
                "id": _CONTACTS,
                "name": "client_client",
                "object_type": "standard",
                "fetch_url": "client",
            }
        return super().custom_object(ref)


# Spec for each rule of the "UI Capture" step, by position. None: a rule the
# CLI writes another way. q0[12] is the Owner picker's (`fields_v2` with an
# owner overwrite); the CLI's `owner` rule is the Fields picker's, q0[13].
# q1[4] is the Stage picker's time_in_stage; the CLI writes the Fields
# picker's (test_literal_rules_match_the_ui_capture).
_UI_CAPTURE_SPECS = [
    [
        {"field": "rk_dropdown", "op": "is_any_of", "value": ["Alpha"]},
        {"field": "rk_dropdown", "op": "not_any_of", "value": ["Gamma"]},
        {"field": "rk_dropdown", "op": "!=", "value": "Alpha"},
        {"field": "rk_dropdown", "op": "is_blank"},
        {"field": "stage", "op": "is_any_of", "value": ["Open"]},
        {"field": "stage", "op": "not_any_of", "value": ["Open"]},
        {"field": "stage", "op": "!=", "value": "Open"},
        {"field": "rk_rel", "op": "is_any_of", "value": [_RELATED_REC]},
        {"field": "rk_rating", "op": ">=", "value": 3},
        {"field": "rk_rating", "op": "is_any_of", "value": [2, 3]},
        {"field": "rk_checkboxes", "op": "contains", "value": "C1"},
        {"field": "rk_checkboxes", "op": "not_any_of", "value": ["C2"]},
        None,
        {"field": "owner", "op": "is_me"},
        {"field": "rk_integer", "op": ">=", "value": 90},
        {"field": "rk_decimal", "op": "<", "value": 40},
        {"field": "rk_member", "op": "is_any_of", "value": _MEMBERS},
        {"field": "rk_checkbox", "op": "is_checked"},
        {"field": "rk_status", "op": "=", "value": "Open"},
        {"field": "rk_ynm", "op": "=", "value": "Yes"},
    ],
    [
        {"field": "rk_text", "op": "contains", "value": "j"},
        {"field": "rk_text", "op": "!=", "value": "x"},
        {"field": "rk_date", "op": "between", "value": ["2026-10-14", "2026-10-16"]},
        {"field": "rk_datetime", "op": "<", "value": "2026-10-14T04:00:00.000Z"},
        None,
        lambda: Field("stage").left_stage("Open", later_than_or_on="2026-10-14"),
    ],
]


def _ui_capture_rules():
    raw = load_fixture("automations/condition_literal_rules_ui_capture.raw.json")
    (step,) = [s for s in raw["steps"] if s["user_description"] == "UI Capture"]
    groups = step["step_condition"]["filter_config"]["query"]
    return [
        pytest.param(spec, clause, id=f"q{g}[{i}]")
        for g, (specs, group) in enumerate(zip(_UI_CAPTURE_SPECS, groups, strict=True))
        for i, (spec, clause) in enumerate(zip(specs, group["filters"], strict=True))
        if spec is not None
    ]


@pytest.mark.parametrize(("rule", "captured"), _ui_capture_rules())
def test_ui_capture_rules_match(rule, captured):
    clause = _laid_out(rule, _RULE_KINDS, _RuleKindsSchema())
    expected = _wire(captured)
    if isinstance(rule, dict) and rule["field"] in ("rk_integer", "rk_decimal"):
        # The editor writes a number as a string; the CLI sends the number.
        expected["value"] = rule["value"]
    assert clause == expected


def _contacts_rules():
    raw = load_fixture("automations/condition_literal_rules_contacts.raw.json")
    search, condition = (
        s for s in raw["steps"] if s["step_type"] in ("search_records", "condition")
    )
    ((found,),) = [
        g["filters"] for g in search["action_search_records"]["filter_config"]["query"]
    ]
    ((checked,),) = [
        g["filters"] for g in condition["step_condition"]["filter_config"]["query"]
    ]
    return found, checked


def test_contacts_rules_match_the_ui_capture():
    found, checked = _contacts_rules()
    schema = _RuleKindsSchema()
    spec = {"field": "email", "op": "=", "value": "person@example.com"}
    assert _laid_out(spec, "client_client", schema) == _wire(found)
    spec = {"field": "email", "op": "contains", "value": "@"}
    assert _laid_out(spec, "client_client", schema) == _wire(checked)


def test_contacts_variable_rule_on_a_custom_field():
    spec = {"field": "special_arrangements", "op": "is_any_of", "variable": "strs"}
    with filter_context("client_client", client=_RuleKindsSchema()):
        (clause,) = as_filter_config(from_spec({"all": [spec]}, _STRINGS))["query"][0][
            "filters"
        ]
    assert clause == {
        "type": "fields_v2",
        "subtype": "custom",
        "field": '"custom"::e70a46ea-dac6-4e75-8896-0c8ce972ea95',
        "condition": "has_any",
        "value": "strs",
        "value_type": "variable",
    }


_EMAIL_VARIABLE = {"contact_email": {"data_type": "string", "is_array": False}}


def _contacts_variable_rule():
    raw = load_fixture("automations/condition_variable_rhs_contacts.raw.json")
    (step,) = [s for s in raw["steps"] if s["step_type"] == "condition"]
    ((rule,),) = [
        g["filters"] for g in step["step_condition"]["filter_config"]["query"]
    ]
    return _wire(rule)


def _string_variable_clause(spec, obj):
    with filter_context(obj, client=_RuleKindsSchema()):
        (clause,) = as_filter_config(from_spec({"all": [spec]}, _EMAIL_VARIABLE))[
            "query"
        ][0]["filters"]
    return clause


def test_email_contains_a_string_variable_matches_the_ui_capture():
    spec = {"field": "email", "op": "contains", "variable": "contact_email"}
    clause = _string_variable_clause(spec, "client_client")
    assert clause == _contacts_variable_rule()


def test_email_equals_a_string_variable():
    spec = {"field": "email", "op": "=", "variable": "contact_email"}
    clause = _string_variable_clause(spec, "client_client")
    expected = _contacts_variable_rule()
    expected["condition"] = "="
    assert clause == expected


@pytest.mark.parametrize("op", ["=", "contains"])
def test_custom_text_field_compared_to_a_string_variable(op):
    spec = {"field": "rk_text", "op": op, "variable": "contact_email"}
    assert _string_variable_clause(spec, _RULE_KINDS) == {
        "type": "fields_v2",
        "subtype": "custom",
        "field": '"custom"::20ec6f12-3876-4281-a9d4-62ba71f592ca',
        "condition": op,
        "value": "contact_email",
        "value_type": "variable",
    }


def test_number_values_stay_numbers():
    rule = {"field": "rk_integer", "op": ">=", "value": 90}
    assert _laid_out(rule, _RULE_KINDS, _RuleKindsSchema())["value"] == 90


@pytest.mark.parametrize(
    "rule",
    [
        {"field": "rk_rating", "op": ">=", "value": 7},
        {"field": "rk_rating", "op": "is_any_of", "value": [3, 7]},
    ],
    ids=["single", "list"],
)
def test_rating_value_with_no_option_is_refused(rule):
    with pytest.raises(ValueError, match="no option '7'. Valid options: 2, 3"):
        _laid_out(rule, _RULE_KINDS, _RuleKindsSchema())


# ---------------------------------------------------------------------------
# Relative dates: Within Past / Within Future / Not Within Past / Not Within
# Future, as the server takes them (confirmed live 2026-12-08)
# ---------------------------------------------------------------------------

_FDATE = '"custom"::53a730c8-851b-4421-bbe7-cd4004ac052e'
_FDATETIME = '"custom"::3d574c03-a420-4175-b64d-5bbdc3f02822'
_RELATIVE_WIRE = {
    "within_past": ("between", "past"),
    "within_future": ("between", "future"),
    "not_within_past": ("!between", "past"),
    "not_within_future": ("!between", "future"),
}


@pytest.mark.parametrize("op", list(_RELATIVE_WIRE))
@pytest.mark.parametrize(
    ("field", "wire_field", "unit"),
    [
        ("fdate", _FDATE, "days"),
        ("fdatetime", _FDATETIME, "days"),
        ("fdatetime", _FDATETIME, "hours"),
    ],
    ids=["date-days", "datetime-days", "datetime-hours"],
)
def test_relative_date_clause(op, field, wire_field, unit):
    condition, direction = _RELATIVE_WIRE[op]
    expected = {
        "type": "fields_v2",
        "subtype": "custom",
        "field": wire_field,
        "condition": condition,
        "value": {"unit": unit, "anchor": "now", "offset": "7", "direction": direction},
    }
    assert _clauses({"field": field, "op": op, unit: 7}) == [expected]
    dsl = getattr(Field(field), op)(**{unit: 7})
    with filter_context("policies_policy", client=StubClient()):
        (clause,) = as_filter_config(dsl)["query"][0]["filters"]
    assert clause == expected


def test_relative_date_on_a_default_field():
    (clause,) = _clauses({"field": "created", "op": "within_past", "days": 1})
    assert clause == {
        "type": "fields",
        "subtype": "non_custom",
        "field": "created",
        "condition": "between",
        "value": {"unit": "days", "anchor": "now", "offset": "1", "direction": "past"},
    }


@pytest.mark.parametrize("field_type", ["date", "datetime"])
def test_field_type_ops_list_the_relative_date_ops(field_type):
    assert set(_RELATIVE_WIRE) <= set(field_type_ops(field_type))
    assert not set(_RELATIVE_WIRE) & set(field_type_ops("text"))


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({}, 'op "within_past" takes exactly one of: days, hours'),
        ({"days": 1, "hours": 2}, 'op "within_past" takes exactly one of: days, hours'),
        (
            {"days": 0},
            'op "within_past": days must be a whole number of 1 or more, got 0',
        ),
        (
            {"days": -3},
            'op "within_past": days must be a whole number of 1 or more, got -3',
        ),
        (
            {"hours": 1.5},
            'op "within_past": hours must be a whole number of 1 or more, got 1.5',
        ),
        (
            {"days": "7"},
            'op "within_past": days must be a whole number of 1 or more, got "7"',
        ),
        (
            {"days": True},
            'op "within_past": days must be a whole number of 1 or more, got true',
        ),
        ({"value": 7}, 'op "within_past" takes days or hours, not "value"'),
        (
            {"days": 7, "value": [1, 2]},
            'op "within_past" takes days or hours, not "value"',
        ),
        ({"days": 7, "units": "days"}, "unknown keys in condition: ['units']"),
    ],
)
def test_relative_date_refusals(spec, message):
    with pytest.raises(ValueError) as e:
        from_spec({"field": "fdatetime", "op": "within_past", **spec})
    assert str(e.value) == message


def test_relative_date_refuses_a_variable():
    with pytest.raises(ValueError) as e:
        from_spec(
            {"field": "fdatetime", "op": "within_future", "variable": "v", "days": 1},
            variables={},
        )
    assert str(e.value) == 'op "within_future" takes days or hours, not "variable"'


def test_relative_date_keys_on_another_op_are_unknown():
    with pytest.raises(ValueError, match=r"unknown keys in condition: \['days'\]"):
        from_spec({"field": "fdate", "op": "=", "value": "2026-12-08", "days": 1})


def test_relative_date_hours_on_a_date_field_is_refused():
    with pytest.raises(ValueError) as e:
        _clauses({"field": "fdate", "op": "not_within_future", "hours": 3})
    assert str(e.value) == (
        "op \"not_within_future\" on field 'fdate' (date) takes days; hours needs "
        "a date-time field"
    )


@pytest.mark.parametrize("field", ["ftext", "finteger", "stage"])
def test_relative_date_refused_off_a_date_field(field):
    with pytest.raises(ValueError, match="does not support condition 'within_past'"):
        _clauses({"field": field, "op": "within_past", "days": 7})


def test_absolute_between_is_unchanged():
    (clause,) = _clauses(
        {"field": "fdate", "op": "between", "value": ["2026-12-01", "2026-12-08"]}
    )
    assert clause["condition"] == "between"
    assert clause["value"] == ["2026-12-01", "2026-12-08"]


# Within Past 7 days on a date field and Within Future 12 hours on a date-time
# field, saved in the editor (see the fixture).


class _RelativeDatesSchema(_CapturedSchema):
    FIELDS = {
        **_CapturedSchema.FIELDS,
        _PIPELINE: [
            _field(
                "estimated_close_date",
                "9e622ee1-3b9e-4284-adbc-7f89a9b99d33",
                "date",
                True,
            ),
            _field(
                "actual_close_date",
                "e41a5d47-d358-4c29-b2e1-1d5937fe92d7",
                "datetime",
                True,
            ),
        ],
    }


_RELATIVE_DATE_SPECS = [
    {"field": "estimated_close_date", "op": "within_past", "days": 7},
    {"field": "actual_close_date", "op": "within_future", "hours": 12},
]


def _relative_dates_step():
    raw = load_fixture("automations/condition_relative_dates.raw.json")
    (step,) = [s for s in raw["steps"] if s["step_type"] == "condition"]
    return raw, step


def _relative_dates_compiled(specs):
    with filter_context(_PIPELINE, client=_RelativeDatesSchema()):
        return as_filter_config(from_spec({"all": specs}))["query"][0]["filters"]


def test_relative_date_rules_match_the_ui_capture():
    _, step = _relative_dates_step()
    captured = step["step_condition"]["filter_config"]["query"][0]["filters"][:2]
    assert _relative_dates_compiled(_RELATIVE_DATE_SPECS) == [
        _wire(c) for c in captured
    ]


def test_ui_built_relative_date_rules_normalize_unchanged():
    _, step = _relative_dates_step()
    raw = step["step_condition"]["filter_config"]
    assert normalize_filter_config(copy.deepcopy(raw)) == raw


@pytest.mark.parametrize("days", [7, 8], ids=["unchanged", "changed"])
def test_update_keeps_the_editor_text_and_layout_of_a_relative_rule(days):
    from kizen_builder.tools.planners.automations import (
        _keep_rule_descriptions_and_layouts,
    )

    raw, step = _relative_dates_step()
    live = step["step_condition"]["filter_config"]["query"][0]["filters"]
    specs = [{**_RELATIVE_DATE_SPECS[0], "days": days}, _RELATIVE_DATE_SPECS[1]]
    payload = {
        "steps": [
            {
                "id": step["id"],
                "type": "condition",
                "step_condition": {
                    "filter_config": {
                        "query": [{"filters": _relative_dates_compiled(specs)}]
                    }
                },
            }
        ]
    }
    _keep_rule_descriptions_and_layouts(payload, raw)
    sent = payload["steps"][0]["step_condition"]["filter_config"]["query"][0]
    first, second = sent["filters"]
    assert second == live[1]
    if days == 7:
        assert first == live[0]
    else:
        assert "description" not in first
        assert "view_model" not in first


# ---------------------------------------------------------------------------
# Record variable fields and variable_value. The captured rule is the third
# in condition_relative_dates.raw.json: Variable Value 'got_msg' Equals
# Record Variable Field 'rec_var' 'Name', saved in the UI 2026-12-08.
# ---------------------------------------------------------------------------

_NAME = "d3435ba5-8cdb-494b-9748-c8c1c8e1fcea"
_SCORE = "5e7ddf4a-5f0a-46f1-8d8b-e9b8fb597405"
_DUE = "faee370e-9c3b-4405-bb15-9b3ddf5d7b3f"


class _RecordVariableSchema(_RelativeDatesSchema):
    OBJECTS = {
        **_CapturedSchema.OBJECTS,
        _PIPELINE: {
            **_CapturedSchema.OBJECTS[_PIPELINE],
            "description": None,
            "entity_name": "object with workflow",
            "object_name": "object with workflow",
        },
    }
    FIELDS = {
        **_RelativeDatesSchema.FIELDS,
        _PIPELINE: [
            *_RelativeDatesSchema.FIELDS[_PIPELINE],
            _field("name", _NAME, "text", True),
            _field("score", _SCORE, "integer"),
            _field("due", _DUE, "date"),
            _field("stage", "0e0d4c35-1c1f-4f0e-9d5d-6a1b2c3d4e5f", "status", True),
            *_CapturedSchema.FIELDS[_PIPELINE],
        ],
    }


_RECORD_VARIABLES = {
    "rec_var": {"data_type": "entity", "is_array": False, "data_subtype": _PIPELINE},
    "recs": {"data_type": "entity", "is_array": True, "data_subtype": _PIPELINE},
    "got_msg": {"data_type": "string", "is_array": False, "data_subtype": None},
    "n_var": {"data_type": "number", "is_array": False, "data_subtype": None},
    "d_var": {"data_type": "date", "is_array": False, "data_subtype": None},
    "dt_var": {"data_type": "datetime", "is_array": False, "data_subtype": None},
    "flag": {"data_type": "boolean", "is_array": False, "data_subtype": None},
    "names": {"data_type": "string", "is_array": True, "data_subtype": None},
}


def _compile_rv(spec, variables=_RECORD_VARIABLES):
    with filter_context(_PIPELINE, client=_RecordVariableSchema()):
        (clause,) = as_filter_config(from_spec({"all": [spec]}, variables))["query"][0][
            "filters"
        ]
    return clause


def test_variable_vs_record_variable_field_matches_the_ui_capture():
    raw, step = _relative_dates_step()
    captured = step["step_condition"]["filter_config"]["query"][0]["filters"][2]
    variables = {
        v["name"]: {
            "data_type": v["data_type"],
            "is_array": v["is_array"],
            "data_subtype": (v["data_subtype"] or {}).get("id"),
        }
        for v in raw["variables"]
    }
    spec = {
        "variable_value": "got_msg",
        "op": "=",
        "record_variable_field": "rec_var.name",
    }
    expected = {k: v for k, v in captured.items() if k != "description"}
    assert _compile_rv(spec, variables) == expected


def _rvf_layout_token(clause):
    return dict(clause["view_model"])["condition"]


@pytest.mark.parametrize(
    ("variable", "op", "field", "condition", "token"),
    [
        ("got_msg", "not_contains", "name", "!contains", "does_not_contain"),
        ("n_var", ">=", "score", ">=", "more_than_or_equal_to"),
        ("d_var", "<", "due", "<", "earlier_than"),
        ("dt_var", "<=", "due", "<=", "earlier_than_or_on"),
    ],
)
def test_variable_vs_record_variable_field_by_kind(
    variable, op, field, condition, token
):
    clause = _compile_rv(
        {
            "variable_value": variable,
            "op": op,
            "record_variable_field": f"rec_var.{field}",
        }
    )
    field_id = {"name": _NAME, "score": _SCORE, "due": _DUE}[field]
    assert {k: v for k, v in clause.items() if k != "view_model"} == {
        "type": "variable",
        "subtype": "automation_variable",
        "lhs_variable_name": variable,
        "condition": condition,
        "rhs_value": "rec_var",
        "rhs_value_type": "entity_variable_field",
        "value_type": "entity_variable_field",
        "entity_variable_field": field_id,
    }
    layout = dict(clause["view_model"])
    assert layout["condition"] == token
    assert (
        layout["lhs_variable"]["data_type"] == _RECORD_VARIABLES[variable]["data_type"]
    )
    assert layout["entity_variable_field"]["url"] == (
        f"/custom-objects/{_PIPELINE}/fields/{field_id}"
    )


@pytest.mark.parametrize(
    ("variable", "op", "value", "condition", "rhs_value"),
    [
        ("got_msg", "starts_with", "x", "starts_with", "x"),
        ("n_var", ">=", 5.5, ">=", "5.5"),
        ("n_var", "!=", 5, "!=", "5"),
        ("d_var", ">", "2026-12-01", ">", "2026-12-01"),
        ("dt_var", "=", "2026-12-01T10:00:00Z", "=", "2026-12-01T10:00:00Z"),
    ],
)
def test_variable_value_vs_a_static_value(variable, op, value, condition, rhs_value):
    clause = _compile_rv({"variable_value": variable, "op": op, "value": value})
    assert clause == {
        "type": "variable",
        "subtype": "automation_variable",
        "lhs_variable_name": variable,
        "condition": condition,
        "rhs_value": rhs_value,
        "rhs_value_type": "static",
    }


@pytest.mark.parametrize(
    ("field", "op", "head", "condition"),
    [
        (
            "name",
            "ends_with",
            {"type": "fields", "subtype": "non_custom", "field": "name"},
            "ends_with",
        ),
        (
            "name",
            "not_contains",
            {"type": "fields", "subtype": "non_custom", "field": "name"},
            "!contains",
        ),
        (
            "score",
            ">",
            {"type": "fields_v2", "subtype": "custom", "field": f'"custom"::{_SCORE}'},
            ">",
        ),
        (
            "due",
            "<",
            {"type": "fields_v2", "subtype": "custom", "field": f'"custom"::{_DUE}'},
            "<",
        ),
    ],
)
def test_field_vs_record_variable_field(field, op, head, condition):
    clause = _compile_rv(
        {"field": field, "op": op, "record_variable_field": f"rec_var.{field}"}
    )
    field_id = {"name": _NAME, "score": _SCORE, "due": _DUE}[field]
    assert clause == {
        **head,
        "condition": condition,
        "value": "rec_var",
        "value_type": "entity_variable_field",
        "entity_variable_field": field_id,
    }


def test_record_variable_field_takes_the_field_uuid():
    clause = _compile_rv(
        {"field": "due", "op": "=", "record_variable_field": f"rec_var.{_DUE}"}
    )
    assert clause["entity_variable_field"] == _DUE


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (
            {"field": "name", "op": "=", "value": "x", "record_variable_field": "a.b"},
            'a condition takes one of "value", "variable" or "record_variable_field"',
        ),
        (
            {
                "field": "name",
                "op": "=",
                "variable": "x",
                "record_variable_field": "a.b",
            },
            'a condition takes one of "value", "variable" or "record_variable_field"',
        ),
        (
            {
                "variable_value": "got_msg",
                "op": "=",
                "value": "x",
                "record_variable_field": "rec_var.name",
            },
            'a condition takes one of "value", "variable" or "record_variable_field"',
        ),
        (
            {"field": "name", "op": "=", "record_variable_field": "rec_var"},
            "record_variable_field 'rec_var' names a record variable and its field, "
            'as "<variable>.<field>"',
        ),
        (
            {"variable_value": "got_msg", "op": "="},
            '"variable_value" takes a string or number "value", or a '
            '"record_variable_field"',
        ),
        (
            {"variable_value": "got_msg", "op": "=", "value": ["x"]},
            '"variable_value" takes a string or number "value", or a '
            '"record_variable_field"',
        ),
        (
            {"variable_value": "got_msg", "op": "=", "field": "name", "value": "x"},
            "unknown keys in condition: ['field']",
        ),
    ],
)
def test_record_variable_field_spec_errors(spec, message):
    with pytest.raises(ValueError) as e:
        _compile_rv(spec)
    assert not isinstance(e.value, VariableReferenceError)
    assert str(e.value) == message


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (
            {"field": "name", "op": "=", "record_variable_field": "nope.name"},
            "variable 'nope' isn't declared in this automation",
        ),
        (
            {"variable_value": "nope", "op": "=", "value": "x"},
            "variable 'nope' isn't declared in this automation",
        ),
        (
            {"field": "name", "op": "=", "record_variable_field": "recs.name"},
            "variable 'recs' doesn't hold one record, so it has no fields to compare",
        ),
        (
            {"field": "name", "op": "=", "record_variable_field": "got_msg.name"},
            "variable 'got_msg' doesn't hold one record, so it has no fields to "
            "compare",
        ),
        (
            {"field": "name", "op": "=", "record_variable_field": "rec_var.nope"},
            "object_with_workflow has no field 'nope'",
        ),
        (
            {
                "field": "score",
                "op": "contains",
                "record_variable_field": "rec_var.score",
            },
            "op 'contains' can't compare field 'score' (integer) to a record "
            "variable field. Use one of: =, !=, <, <=, >, >=",
        ),
        (
            {"field": "name", "op": "<", "record_variable_field": "rec_var.name"},
            "op '<' can't compare field 'name' (text) to a record variable field. "
            "Use one of: =, !=, contains, not_contains, starts_with, ends_with",
        ),
        (
            {"field": "stage", "op": "=", "record_variable_field": "rec_var.name"},
            "field 'stage' (status) can't be compared to a record variable field. "
            "Types that can: date, datetime, decimal, email, integer, money, text",
        ),
        (
            {
                "variable_value": "d_var",
                "op": "contains",
                "record_variable_field": "rec_var.due",
            },
            "op 'contains' can't compare variable 'd_var' (date) to a record "
            "variable field. Use one of: =, !=, <, <=, >, >=",
        ),
        (
            {"variable_value": "got_msg", "op": ">", "value": "x"},
            "op '>' can't compare variable 'got_msg' (string) to a value. Use one "
            "of: =, !=, contains, not_contains, starts_with, ends_with",
        ),
        (
            {"variable_value": "flag", "op": "=", "value": "x"},
            'variable \'flag\' is a boolean; test it with "op": "=" and "value": '
            "true or false",
        ),
        (
            {"variable_value": "names", "op": "=", "value": "x"},
            "variable 'names' (string array) can't be compared to a value. Types "
            "that can: date, datetime, number, string",
        ),
    ],
)
def test_record_variable_field_declaration_errors(spec, message):
    with pytest.raises(VariableReferenceError) as e:
        _compile_rv(spec)
    assert str(e.value) == message


@pytest.mark.parametrize(
    "clause",
    [
        {"field": "name", "op": "=", "record_variable_field": "rec_var.name"},
        {"variable_value": "got_msg", "op": "=", "value": "x"},
        {"record_variable": "rec_var", "field": "fdropdown", "op": "is_blank"},
    ],
)
def test_record_variable_keys_need_an_automation_step(clause):
    message = (
        '"variable", "variable_value", "record_variable" and '
        '"record_variable_field" use automation variables and only work in a '
        "condition, search_records or find_single_record step's filter_config"
    )
    with pytest.raises(ValueError) as e:
        render_search_filters({"all": [clause]}, "policies_policy", client=StubClient())
    assert str(e.value) == message


# ---------------------------------------------------------------------------
# record_variable: a field of the record in a record variable, and relative
# dates on a variable. condition_record_variable_rules.raw.json holds six
# rules saved in the editor 2026-12-08.
# ---------------------------------------------------------------------------

_PROJECTS = "cc7d418b-329b-4fd3-9324-c6673b6f34a8"
_P_NAME = "88891d0d-eb77-4e06-9c93-a04fce58d225"
_P_SUMMARY = "20ec6f12-3876-4281-a9d4-62ba71f592ca"
_P_KIND = "6f0f110a-2ff7-4bc4-abcd-a7343d022987"
_P_ALPHA = "b3446d7c-5ef3-4a4e-9945-06298946d76e"
_C_EMAIL = "b80bcdf9-76ba-4f45-9258-35a9b2f4dede"


class _RecordVariableRulesSchema(_RecordVariableSchema):
    OBJECTS = {
        **_RecordVariableSchema.OBJECTS,
        _PROJECTS: {
            "name": "projects",
            "object_type": "pipeline",
            "fetch_url": "pipeline",
            "description": None,
            "entity_name": "Project",
            "object_name": "Projects",
        },
    }
    FIELDS = {
        **_RecordVariableSchema.FIELDS,
        _PROJECTS: [
            _field("name", _P_NAME, "text", True),
            _field("summary", _P_SUMMARY, "text"),
            _field("score", _SCORE, "integer"),
            _field("due", _DUE, "date"),
            _field("due_at", "7f5b4455-cac2-4f0e-b51e-2877c1689f63", "datetime"),
            _with_options(_field("kind", _P_KIND, "dropdown"), Alpha=_P_ALPHA),
            _field("done", "b36878da-0512-4e4b-b10a-e9aaa4843a01", "checkbox"),
            _field("stage", "28548924-eac7-452b-be16-c12a24ee35fb", "dropdown", True),
        ],
        "contacts-object-id": [_field("email", _C_EMAIL, "email", True)],
    }


def _record_variable_rules_step():
    raw = load_fixture("automations/condition_record_variable_rules.raw.json")
    (step,) = [s for s in raw["steps"] if s["step_type"] == "condition"]
    variables = {
        v["name"]: {
            "data_type": v["data_type"],
            "is_array": v["is_array"],
            "data_subtype": (v["data_subtype"] or {}).get("id"),
        }
        for v in raw["variables"]
    }
    return step, variables


_RV_VARIABLES = {
    **_record_variable_rules_step()[1],
    "contact": {
        "data_type": "entity",
        "is_array": False,
        "data_subtype": "contacts-object-id",
    },
    "kinds": {"data_type": "string", "is_array": True, "data_subtype": None},
    "recs": {"data_type": "entity", "is_array": True, "data_subtype": _PROJECTS},
    "n_var": {"data_type": "number", "is_array": False, "data_subtype": None},
}


def _compile_rules(specs, variables=_RV_VARIABLES):
    with filter_context(_PIPELINE, client=_RecordVariableRulesSchema()):
        return as_filter_config(from_spec({"any": specs}, variables))["query"][0][
            "filters"
        ]


# The UI save's rules, in its order, and whether the CLI writes the layout:
# Kizen lays out the other two as the editor does (2026-12-08).
_UI_RULES = [
    ({"record_variable": "rec_var", "field": "name", "op": "=", "value": "x"}, False),
    ({"variable_value": "d_var", "op": "within_past", "days": 7}, True),
    ({"variable_value": "dt_var", "op": "not_within_future", "hours": 12}, True),
    (
        {
            "record_variable": "rec_var",
            "field": "summary",
            "op": "=",
            "variable": "got_msg",
        },
        False,
    ),
    (
        {
            "record_variable": "rec_var",
            "field": "score",
            "op": "<",
            "record_variable_field": "rec_b.score",
        },
        True,
    ),
    (
        {"record_variable": "rec_var", "field": "due", "op": "within_past", "days": 7},
        True,
    ),
]


def test_record_variable_rules_match_the_ui_save():
    step, variables = _record_variable_rules_step()
    captured = step["step_condition"]["filter_config"]["query"][0]["filters"]
    compiled = _compile_rules([spec for spec, _ in _UI_RULES], variables)
    expected = [
        {k: v for k, v in c.items() if k != "description"} if laid else _wire(c)
        for c, (_, laid) in zip(captured, _UI_RULES, strict=True)
    ]
    assert compiled == expected


def _on_rec_var(field, condition, value, **extra):
    return {
        "type": "variable",
        "subtype": "entity_variable_field",
        "entity_variable_name": "rec_var",
        "field": field,
        "condition": condition,
        "value": value,
        **extra,
    }


_RELATIVE_7 = {"unit": "days", "anchor": "now", "offset": "7", "direction": "past"}


@pytest.mark.parametrize(
    ("spec", "rule"),
    [
        # A value.
        (
            {"field": "summary", "op": "contains", "value": "x"},
            _on_rec_var("summary", "contains", "x"),
        ),
        ({"field": "score", "op": ">", "value": 3}, _on_rec_var("score", ">", 3)),
        (
            {"field": "kind", "op": "=", "value": "Alpha"},
            _on_rec_var("kind", "=", _P_ALPHA),
        ),
        (
            {"field": "kind", "op": "is_any_of", "value": ["Alpha"]},
            _on_rec_var("kind", "is_any_of", [_P_ALPHA]),
        ),
        ({"field": "done", "op": "is_checked"}, _on_rec_var("done", "=", True)),
        (
            {"field": "summary", "op": "not_blank"},
            _on_rec_var("summary", "is_blank", False),
        ),
        # A default field and a field given by UUID: the api_name either way.
        ({"field": "name", "op": "=", "value": "x"}, _on_rec_var("name", "=", "x")),
        ({"field": _P_NAME, "op": "=", "value": "x"}, _on_rec_var("name", "=", "x")),
        (
            {"field": _P_SUMMARY, "op": "=", "value": "x"},
            _on_rec_var("summary", "=", "x"),
        ),
        # A variable.
        (
            {"field": "summary", "op": "contains", "variable": "got_msg"},
            _on_rec_var("summary", "contains", "got_msg", value_type="variable"),
        ),
        (
            {"field": "kind", "op": "not_any_of", "variable": "kinds"},
            _on_rec_var("kind", "is_none_of", "kinds", value_type="variable"),
        ),
    ],
)
def test_record_variable_rule_kizen_lays_out(spec, rule):
    (clause,) = _compile_rules([{"record_variable": "rec_var", **spec}])
    assert clause == rule


def _layout(clause):
    return dict(clause["view_model"])


@pytest.mark.parametrize(
    ("spec", "condition", "token"),
    [
        (
            {"field": "summary", "op": "=", "record_variable_field": "rec_b.summary"},
            "=",
            "equals",
        ),
        (
            {
                "field": "summary",
                "op": "not_contains",
                "record_variable_field": "rec_b.name",
            },
            "!contains",
            "does_not_contain",
        ),
        (
            {"field": "score", "op": ">=", "record_variable_field": "rec_b.score"},
            ">=",
            "more_than_or_equal_to",
        ),
        (
            {"field": "due", "op": "<", "record_variable_field": "rec_b.due"},
            "<",
            "earlier_than",
        ),
    ],
)
def test_record_variable_rule_vs_another_record_variable_field(spec, condition, token):
    (clause,) = _compile_rules([{"record_variable": "rec_var", **spec}])
    rhs = spec["record_variable_field"].split(".")[1]
    rhs_id = {"summary": _P_SUMMARY, "name": _P_NAME, "score": _SCORE, "due": _DUE}[rhs]
    assert _wire(clause) == _on_rec_var(
        spec["field"],
        condition,
        "rec_b",
        value_type="entity_variable_field",
        entity_variable_field=rhs_id,
    )
    layout = _layout(clause)
    assert layout["condition"] == token
    assert layout["value_type"] == "entity_variable_field"
    assert layout["rhs_entity_variable"]["name"] == "rec_b"
    assert layout["rhs_entity_variable_field"]["url"] == (
        f"/custom-objects/{_PROJECTS}/fields/{rhs_id}"
    )
    # The filtered object, not the record variable's.
    assert dict(layout["filter_type"]["vars"])["custom_object_id"] == _PIPELINE


@pytest.mark.parametrize(
    ("spec", "value", "token", "interval"),
    [
        (
            {"field": "due", "op": "within_past", "days": 7},
            _RELATIVE_7,
            "within_past",
            ("7", "days"),
        ),
        (
            {"field": "due_at", "op": "not_within_future", "hours": 12},
            {"unit": "hours", "anchor": "now", "offset": "12", "direction": "future"},
            "not_within_future",
            ("12", "hours"),
        ),
    ],
)
def test_record_variable_rule_relative_date(spec, value, token, interval):
    (clause,) = _compile_rules([{"record_variable": "rec_var", **spec}])
    condition = "between" if token.startswith("within") else "!between"
    assert _wire(clause) == _on_rec_var(spec["field"], condition, value)
    layout = clause["view_model"]
    assert layout[3:] == [
        ["condition", token],
        ["value_type", "static"],
        ["interval_value", interval[0]],
        ["interval", interval[1]],
    ]


def test_contacts_record_variable_rule():
    (clause,) = _compile_rules(
        [{"record_variable": "contact", "field": "email", "op": "=", "value": "a@b.co"}]
    )
    assert clause == {
        "type": "variable",
        "subtype": "entity_variable_field",
        "entity_variable_name": "contact",
        "field": "email",
        "condition": "=",
        "value": "a@b.co",
    }


@pytest.mark.parametrize(
    ("op", "variable", "unit", "condition"),
    [
        ("within_past", "d_var", "days", "between"),
        ("within_future", "dt_var", "hours", "between"),
        ("not_within_past", "dt_var", "days", "!between"),
        ("not_within_future", "d_var", "days", "!between"),
    ],
)
def test_variable_value_relative_dates(op, variable, unit, condition):
    (clause,) = _compile_rules([{"variable_value": variable, "op": op, unit: 3}])
    direction = "past" if "past" in op else "future"
    assert _wire(clause) == {
        "type": "variable",
        "subtype": "automation_variable",
        "lhs_variable_name": variable,
        "condition": condition,
        "rhs_value": {
            "unit": unit,
            "anchor": "now",
            "offset": "3",
            "direction": direction,
        },
        "rhs_value_type": "static",
    }
    assert clause["view_model"][1:] == [
        [
            "lhs_variable",
            {
                "name": variable,
                "is_array": False,
                "data_type": _RV_VARIABLES[variable]["data_type"],
            },
        ],
        ["condition", op],
        ["value_type", "static"],
        ["interval_value", "3"],
        ["interval", unit],
    ]


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (
            {"record_variable": "nope", "field": "name", "op": "=", "value": "x"},
            "variable 'nope' isn't declared in this automation",
        ),
        (
            {"record_variable": "recs", "field": "name", "op": "=", "value": "x"},
            "variable 'recs' doesn't hold one record, so it has no fields to compare",
        ),
        (
            {"record_variable": "got_msg", "field": "name", "op": "=", "value": "x"},
            "variable 'got_msg' doesn't hold one record, so it has no fields to "
            "compare",
        ),
        (
            {"record_variable": "rec_var", "field": "nope", "op": "=", "value": "x"},
            "projects has no field 'nope'",
        ),
        (
            {"record_variable": "rec_var", "field": "stage", "op": "=", "value": "x"},
            "the stage field can't be tested on a record variable",
        ),
        (
            {
                "record_variable": "rec_var",
                "field": "stage",
                "op": "time_in_stage",
                "value": "Open",
                "more_than": 3,
            },
            "the stage field can't be tested on a record variable",
        ),
        (
            {
                "record_variable": "rec_var",
                "field": "summary",
                "op": "<",
                "record_variable_field": "rec_b.summary",
            },
            "op '<' can't compare field 'summary' (text) to a record variable "
            "field. Use one of: =, !=, contains, not_contains, starts_with, "
            "ends_with",
        ),
        (
            {"variable_value": "d_var", "op": "within_past", "hours": 2},
            "op \"within_past\" on variable 'd_var' (date) takes days; hours needs "
            "a date-time variable",
        ),
        (
            {"variable_value": "got_msg", "op": "within_past", "days": 2},
            "op \"within_past\" needs a date or date-time variable; 'got_msg' is "
            "string",
        ),
        (
            {"variable_value": "n_var", "op": "not_within_future", "days": 2},
            "op \"not_within_future\" needs a date or date-time variable; 'n_var' "
            "is number",
        ),
    ],
)
def test_record_variable_and_relative_variable_refusals(spec, message):
    with pytest.raises(VariableReferenceError) as e:
        _compile_rules([spec])
    assert str(e.value) == message


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (
            {
                "record_variable": "rec_var",
                "field": "due",
                "op": "within_past",
                "hours": 2,
            },
            "op \"within_past\" on field 'due' (date) takes days; hours needs a "
            "date-time field",
        ),
        (
            {"variable_value": "d_var", "op": "within_past", "days": 2, "value": "x"},
            'op "within_past" takes days or hours, not "value"',
        ),
        (
            {"variable_value": "d_var", "op": "within_past", "days": 0},
            'op "within_past": days must be a whole number of 1 or more, got 0',
        ),
        (
            {"variable_value": "d_var", "op": "=", "value": "x", "days": 2},
            "unknown keys in condition: ['days']",
        ),
    ],
)
def test_record_variable_and_relative_variable_spec_errors(spec, message):
    with pytest.raises(ValueError) as e:
        _compile_rules([spec])
    assert not isinstance(e.value, VariableReferenceError)
    assert str(e.value) == message


# ---------------------------------------------------------------------------
# No object: a global automation's condition step. Kizen and the editor save
# its layouts with no custom_object_id or object_type in the filter_type vars
# (confirmed live 2026-12-16).
# ---------------------------------------------------------------------------

_TAGS = "f6a89dd0-7e37-42fb-92f6-eef59ddade10"


class _CountedSchema(_RecordVariableSchema):
    def __init__(self):
        self.objects = []

    def custom_object(self, ref):
        self.objects.append(ref)
        return super().custom_object(ref)


def test_filter_context_with_no_object_sets_none():
    schema = _CountedSchema()
    with filter_context(None, client=schema):
        assert get_cx_obj_id() is None
    assert schema.objects == []


_LAID_OUT_VARIABLE_RULES = [
    {"variable_value": "d_var", "op": "within_past", "days": 7},
    {"variable_value": "got_msg", "op": "=", "record_variable_field": "rec_var.name"},
    {"record_variable": "rec_var", "field": "due", "op": "within_past", "days": 7},
]


def _compiled_on(obj):
    with filter_context(obj, client=_RecordVariableSchema()):
        spec = from_spec({"all": _LAID_OUT_VARIABLE_RULES}, _RECORD_VARIABLES)
        return as_filter_config(spec)["query"][0]["filters"]


def test_layouts_with_no_object_name_none_and_are_otherwise_unchanged():
    on_object, global_ = _compiled_on(_PIPELINE), _compiled_on(None)
    for laid_out, rule, kind in zip(
        on_object,
        global_,
        ["variable", "variable", "entity_variable_field"],
        strict=True,
    ):
        assert rule["view_model"][0] == [
            "filter_type",
            {
                "vars": [
                    ["fields_settings_search", True],
                    ["client_tag_field_id", _TAGS],
                ],
                "filter_type": kind,
            },
        ]
        assert {**rule, "view_model": rule["view_model"][1:]} == {
            **laid_out,
            "view_model": laid_out["view_model"][1:],
        }


def test_a_record_field_with_no_object_is_refused():
    with filter_context(None, client=_RecordVariableSchema()):
        spec = from_spec({"all": [{"field": "name", "op": "=", "value": "x"}]})
        with pytest.raises(ValueError, match="^field 'name' has no object"):
            as_filter_config(spec)


# ---------------------------------------------------------------------------
# Boolean and blank variable rules. Kizen writes the editor's layout for
# both: is_yes / is_no, is_blank / is_not_blank (confirmed live 2026-12-16).
# ---------------------------------------------------------------------------

_VARIABLE_RULE = {"type": "variable", "subtype": "automation_variable"}


@pytest.mark.parametrize("value", [True, False])
def test_boolean_variable_rule(value):
    clause = _compile_rv({"variable_value": "flag", "op": "=", "value": value})
    assert clause == {
        **_VARIABLE_RULE,
        "lhs_variable_name": "flag",
        "condition": "=",
        "rhs_value": value,
        "rhs_value_type": "static",
    }


@pytest.mark.parametrize("variable", ["got_msg", "recs", "names", "flag", "d_var"])
@pytest.mark.parametrize(("op", "value"), [("is_blank", True), ("not_blank", False)])
def test_blank_variable_rule(variable, op, value):
    assert _compile_rv({"variable_value": variable, "op": op}) == {
        **_VARIABLE_RULE,
        "lhs_variable_name": variable,
        "condition": "is_blank",
        "value": value,
    }


_NOT_A_BOOLEAN = (
    'variable \'flag\' is a boolean; test it with "op": "=" and "value": true or false'
)
_BOOLEAN_OPS = "Use one of: =, is_blank, not_blank"


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"variable_value": "flag", "op": "=", "value": "true"}, _NOT_A_BOOLEAN),
        ({"variable_value": "flag", "op": "=", "value": 1}, _NOT_A_BOOLEAN),
        ({"variable_value": "flag", "op": "="}, _NOT_A_BOOLEAN),
        (
            {
                "variable_value": "flag",
                "op": "=",
                "record_variable_field": "rec_var.name",
            },
            _NOT_A_BOOLEAN,
        ),
        (
            {"variable_value": "flag", "op": "!=", "value": True},
            f"op '!=' can't test boolean variable 'flag'. {_BOOLEAN_OPS}",
        ),
        (
            {
                "variable_value": "flag",
                "op": ">",
                "record_variable_field": "rec_var.name",
            },
            f"op '>' can't test boolean variable 'flag'. {_BOOLEAN_OPS}",
        ),
        (
            {"variable_value": "flag", "op": "within_past", "days": 2},
            f"op 'within_past' can't test boolean variable 'flag'. {_BOOLEAN_OPS}",
        ),
        (
            {"variable_value": "got_msg", "op": "=", "value": True},
            "variable 'got_msg' (string) takes a string or number \"value\"; true "
            "and false are only for a boolean variable",
        ),
        (
            {"variable_value": "n_var", "op": "!=", "value": False},
            "variable 'n_var' (number) takes a string or number \"value\"; true "
            "and false are only for a boolean variable",
        ),
    ],
)
def test_boolean_refusals(spec, message):
    with pytest.raises(VariableReferenceError) as e:
        _compile_rv(spec)
    assert str(e.value) == message


@pytest.mark.parametrize(
    "spec",
    [
        {"variable_value": "got_msg", "op": "is_blank", "value": "x"},
        {"variable_value": "flag", "op": "is_blank", "value": True},
        {
            "variable_value": "got_msg",
            "op": "is_blank",
            "record_variable_field": "rec_var.name",
        },
        {"variable_value": "d_var", "op": "is_blank", "days": 2},
        {"variable_value": "dt_var", "op": "is_blank", "hours": 2},
    ],
)
@pytest.mark.parametrize("op", ["is_blank", "not_blank"])
def test_blank_takes_no_value(spec, op):
    with pytest.raises(ValueError) as e:
        _compile_rv({**spec, "op": op})
    assert not isinstance(e.value, VariableReferenceError)
    assert str(e.value) == f'op "{op}" takes no "value"'
