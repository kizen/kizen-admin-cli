"""Records CRUD + field delete/options: plan builders and apply dispatch.

Value resolution (option label → uuid, checkbox/number coercion,
relationship refs, raw-fields escape hatch) is pinned here, plus the
apply_plan wiring for the new ``record`` / ``field_option`` kinds and the
``delete`` action.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import httpx
import pytest
import respx
from typer.testing import CliRunner

import kizen_builder.cli as cli
from kizen_builder.cli import records_write
from kizen_builder.tools import plans as plan_tools
from kizen_builder.tools import records as record_tools
from kizen_builder.tools.planners.fields import (
    plan_add_field_options,
    plan_delete_field,
    plan_remove_field_option,
)
from kizen_builder.tools.planners.records import (
    ARCHIVE_CHUNK,
    _resolve_value,
    plan_archive_records,
    plan_create_records,
    plan_set_field,
    plan_unarchive_records,
    plan_update_records,
    plan_upsert_records,
)
from kizen_builder.tools.plans import Plan, PlanError
from tests.conftest import FAKE_BASE_URL, load_fixture

PATIENTS = "patients"
PATIENTS_ID = "ceed733b-9dd9-4bf9-8c52-8ba1ac41da45"
UUID = "00000000-0000-4000-8000-0000000000e1"


def _gender_option_id(name: str) -> str:
    obj = load_fixture(f"objects/{PATIENTS}.json")
    field = next(f for f in obj["fields"] if f["api_name"] == "gender")
    return next(o["id"] for o in field["options"] if o["name"] == name)


def _gender_field_id() -> str:
    obj = load_fixture(f"objects/{PATIENTS}.json")
    return next(f["id"] for f in obj["fields"] if f["api_name"] == "gender")


# ---------------------------------------------------------------------------
# records — get by name
# ---------------------------------------------------------------------------

_NAME_SEARCH = f"{FAKE_BASE_URL}/api/records/{PATIENTS}/search"


@respx.mock
def test_get_by_name_returns_exact_match():
    respx.post(_NAME_SEARCH).mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"id": "r1", "name": "Ada Lovelace"},
                    {"id": "r2", "name": "Ada Lovelace Jr"},  # substring, not exact
                ],
                "next": None,
            },
        )
    )
    rec = record_tools.get_record_by_name(PATIENTS, "ada lovelace")  # case-insensitive
    assert rec["id"] == "r1"
    assert rec["object_api_name"] == PATIENTS


@respx.mock
def test_get_by_name_no_match_raises_lookup():
    respx.post(_NAME_SEARCH).mock(
        return_value=httpx.Response(200, json={"results": [], "next": None})
    )
    with pytest.raises(LookupError):
        record_tools.get_record_by_name(PATIENTS, "Nobody")


@respx.mock
def test_get_by_name_ambiguous_raises_value_error():
    respx.post(_NAME_SEARCH).mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"id": "r1", "name": "Sam"},
                    {"id": "r2", "name": "Sam"},
                ],
                "next": None,
            },
        )
    )
    with pytest.raises(ValueError, match="r1|r2"):
        record_tools.get_record_by_name(PATIENTS, "Sam")


# ---------------------------------------------------------------------------
# records — value resolution
# ---------------------------------------------------------------------------


def test_create_resolves_dropdown_label_to_option_id(patch_live_lookups):
    plan = plan_create_records(PATIENTS, [{"name": "Ada", "gender": "Female"}])
    (op,) = plan.operations
    assert op.action == "create" and op.kind == "record"
    assert op.parent_object_uuid == PATIENTS
    fields = {f["name"]: f["value"] for f in op.payload["fields"]}
    assert fields["name"] == "Ada"
    assert fields["gender"] == {"id": _gender_option_id("Female")}


def test_create_unknown_label_falls_back_to_name(patch_live_lookups):
    plan = plan_create_records(PATIENTS, [{"gender": "Nonbinary"}])
    (op,) = plan.operations
    assert op.payload["fields"][0]["value"] == {"name": "Nonbinary"}


def test_create_unknown_field_errors(patch_live_lookups):
    with pytest.raises(PlanError, match="not_a_field"):
        plan_create_records(PATIENTS, [{"not_a_field": "x"}])


def test_checkbox_and_relationship_coercion(patch_live_lookups):
    obj = load_fixture(f"objects/{PATIENTS}.json")
    checkbox = next(
        f["api_name"] for f in obj["fields"] if f["field_type"] == "checkbox"
    )
    rel = next(
        f["api_name"] for f in obj["fields"] if f["field_type"] == "relationship"
    )
    rec_id = "7d1c5e7a-3f0e-4c1b-9a51-2f4f2a7b6c01"
    plan = plan_create_records(PATIENTS, [{checkbox: "true", rel: rec_id}])
    (op,) = plan.operations
    vals = {f["name"]: f["value"] for f in op.payload["fields"]}
    assert vals[checkbox] is True
    assert vals[rel] == {"id": rec_id}


# ---------------------------------------------------------------------------
# records — relationship values by name, empty values clear
# ---------------------------------------------------------------------------

# patients.encounters targets the `encounters` object.
_ENCOUNTER_SEARCH = f"{FAKE_BASE_URL}/api/records/encounters/search"
_CONTACT_SEARCH = f"{FAKE_BASE_URL}/api/records/client_client/search"
ENC_1 = "11111111-1111-4111-8111-111111111111"
ENC_2 = "22222222-2222-4222-8222-222222222222"
CONTACT_FIELD = {
    "api_name": "contact",
    "field_type": "relationship",
    "relation": {"related_object_object_name": "client_client"},
}


def _results(*rows):
    return httpx.Response(200, json={"results": list(rows), "next": None})


def _encounter_by_name(request):
    rows = {
        "visit one": {"id": ENC_1, "name": "Visit One"},
        "visit two": {"id": ENC_2, "name": "Visit Two"},
    }
    term = request.url.params["search"].lower()
    hits = [r for k, r in rows.items() if term in k]
    return _results(*hits, {"id": "partial", "name": "Visit One Follow-up"})


def _encounters(plan) -> object:
    (op,) = plan.operations
    return next(f["value"] for f in op.payload["fields"] if f["name"] == "encounters")


@respx.mock
@pytest.mark.parametrize("value", ["Visit One", "visit ONE"], ids=["exact", "case"])
def test_relationship_name_resolves_to_record_id(patch_live_lookups, value):
    route = respx.post(_ENCOUNTER_SEARCH).mock(side_effect=_encounter_by_name)
    plan = plan_create_records(PATIENTS, [{"name": "Ada", "encounters": value}])
    assert _encounters(plan) == {"id": ENC_1}
    body = json.loads(route.calls.last.request.content)
    assert body["field_names"] == ["name"]


@respx.mock
def test_relationship_list_mixes_uuid_and_name(patch_live_lookups):
    respx.post(_ENCOUNTER_SEARCH).mock(side_effect=_encounter_by_name)
    plan = plan_create_records(
        PATIENTS, [{"encounters": [ENC_1, "Visit Two", {"id": "explicit"}]}]
    )
    assert _encounters(plan) == [{"id": ENC_1}, {"id": ENC_2}, {"id": "explicit"}]


def test_relationship_list_skips_blank_items(patch_live_lookups):
    plan = plan_create_records(PATIENTS, [{"encounters": [ENC_1, "", None, " "]}])
    assert _encounters(plan) == [{"id": ENC_1}]


@respx.mock
def test_relationship_uuid_skips_the_search(patch_live_lookups):
    route = respx.post(_ENCOUNTER_SEARCH).mock(side_effect=_encounter_by_name)
    plan = plan_update_records(PATIENTS, [{"id": UUID, "encounters": ENC_2}])
    assert _encounters(plan) == {"id": ENC_2}
    assert not route.called


@respx.mock
def test_relationship_name_miss_is_a_plan_error(patch_live_lookups):
    respx.post(_ENCOUNTER_SEARCH).mock(side_effect=_encounter_by_name)
    with pytest.raises(PlanError) as exc:
        plan_create_records(PATIENTS, [{"encounters": "Visit Tow"}])
    assert (
        str(exc.value) == "field 'encounters': no encounters record named 'Visit Tow'"
    )


@respx.mock
def test_relationship_name_ambiguous_lists_the_ids(patch_live_lookups):
    respx.post(_ENCOUNTER_SEARCH).mock(
        return_value=_results({"id": "d1", "name": "Dup"}, {"id": "d2", "name": "dup"})
    )
    with pytest.raises(PlanError) as exc:
        plan_upsert_records(PATIENTS, [{"lookup_value": "Ada", "encounters": "Dup"}])
    assert str(exc.value) == (
        "field 'encounters': 2 records in encounters are named 'Dup': d1, d2. "
        "Pass the UUID instead."
    )


@respx.mock
def test_relationship_searches_once_per_distinct_value(patch_live_lookups):
    route = respx.post(_ENCOUNTER_SEARCH).mock(side_effect=_encounter_by_name)
    rows = [
        {"id": UUID, "encounters": name}
        for name in ["Visit One", "Visit Two", "visit one", "Visit One", "VISIT TWO"]
    ]
    plan = plan_update_records(PATIENTS, rows)
    assert len(plan.operations) == 5
    assert route.call_count == 2


@respx.mock
def test_contact_relationship_resolves_by_email():
    route = respx.post(_CONTACT_SEARCH).mock(
        return_value=_results(
            {
                "id": "c1",
                "fields": {"f": {"name": "email", "value": "Ada@Example.com"}},
            },
            {"id": "c2", "fields": {"f": {"name": "email", "value": "ada@example.co"}}},
        )
    )
    assert _resolve_value(CONTACT_FIELD, "ada@example.com") == {"id": "c1"}
    body = json.loads(route.calls.last.request.content)
    assert body["field_names"] == ["email"]
    with pytest.raises(PlanError) as exc:
        _resolve_value(CONTACT_FIELD, "x@y.com")
    assert str(exc.value) == "field 'contact': no contact with email 'x@y.com'"


@pytest.mark.parametrize(
    "api_name",
    ["gender", "encounters", "pain_level", "date_of_birth", "name", "deceased"],
)
@pytest.mark.parametrize("value", ["", None], ids=["empty", "null"])
def test_empty_value_sends_null_for_every_type(patch_live_lookups, api_name, value):
    plan = plan_update_records(PATIENTS, [{"id": UUID, api_name: value}])
    (op,) = plan.operations
    assert op.payload["fields"] == [{"name": api_name, "value": None}]


@pytest.mark.parametrize("value", ["false", "0", "no"])
def test_checkbox_false_strings_still_send_false(patch_live_lookups, value):
    plan = plan_update_records(PATIENTS, [{"id": UUID, "deceased": value}])
    (op,) = plan.operations
    assert op.payload["fields"][0]["value"] is False


@respx.mock
def test_set_field_resolves_a_relationship_name_to_the_bare_id(patch_live_lookups):
    respx.post(_ENCOUNTER_SEARCH).mock(side_effect=_encounter_by_name)
    plan = plan_set_field(PATIENTS, ["rec-1"], "encounters", "Visit Two")
    (op,) = plan.operations
    assert op.payload["field_value"] == ENC_2


def test_set_field_empty_value_sends_null(patch_live_lookups):
    plan = plan_set_field(PATIENTS, ["rec-1"], "gender", "")
    (op,) = plan.operations
    assert op.payload["field_value"] is None


def test_radio_option_resolves_to_id(patch_live_lookups):
    obj = load_fixture(f"objects/{PATIENTS}.json")
    radio = next(f for f in obj["fields"] if f["field_type"] == "radio")
    option_id = next(o["id"] for o in radio["options"] if o["name"] == "Email")
    plan = plan_create_records(PATIENTS, [{radio["api_name"]: "Email"}])
    (op,) = plan.operations
    assert op.payload["fields"][0]["value"] == {"id": option_id}


def test_rating_field_coerces_to_int(patch_live_lookups):
    obj = load_fixture(f"objects/{PATIENTS}.json")
    rating = next(f for f in obj["fields"] if f["field_type"] == "rating")
    plan = plan_create_records(PATIENTS, [{rating["api_name"]: "3"}])
    (op,) = plan.operations
    assert op.payload["fields"][0]["value"] == 3


def test_raw_fields_passthrough(patch_live_lookups):
    raw = [{"name": "gender", "value": {"id": "explicit"}}]
    plan = plan_create_records(PATIENTS, [{"fields": raw}])
    (op,) = plan.operations
    assert op.payload["fields"] == raw


@pytest.mark.parametrize(
    "plan_records, key",
    [
        (plan_create_records, {}),
        (plan_update_records, {"id": UUID}),
        (plan_upsert_records, {"lookup_value": "Ada"}),
    ],
)
def test_raw_fields_are_sent_with_plain_keys(patch_live_lookups, plan_records, key):
    raw = [{"id": _gender_field_id(), "value": {"id": "explicit"}}]
    plan = plan_records(PATIENTS, [{**key, "pain_level": "3", "fields": raw}])
    (op,) = plan.operations
    assert op.payload["fields"] == [{"name": "pain_level", "value": 3}, *raw]
    assert op.preview["fields"] == 2


@pytest.mark.parametrize(
    "ref",
    [
        {"name": "gender"},
        {"id": _gender_field_id()},
        {"id": _gender_field_id().upper()},
    ],
)
def test_raw_entry_wins_over_plain_key_for_the_same_field(patch_live_lookups, ref):
    raw = [{**ref, "value": {"id": "explicit"}}]
    plan = plan_create_records(
        PATIENTS, [{"name": "Ada", "gender": "Female", "fields": raw}]
    )
    (op,) = plan.operations
    assert op.payload["fields"] == [{"name": "name", "value": "Ada"}, *raw]
    assert op.preview["fields"] == 2


@pytest.mark.parametrize("ref", [{"name": ["gender"]}, {"id": {"x": 1}}])
def test_raw_entry_with_a_malformed_ref_is_passed_through(patch_live_lookups, ref):
    raw = [{**ref, "value": "x"}]
    plan = plan_create_records(PATIENTS, [{"name": "Ada", "fields": raw}])
    (op,) = plan.operations
    assert op.payload["fields"] == [{"name": "name", "value": "Ada"}, *raw]


def test_unknown_plain_key_beside_raw_fields_errors(patch_live_lookups):
    raw = [{"name": "gender", "value": {"id": "explicit"}}]
    with pytest.raises(PlanError, match="not_a_field"):
        plan_create_records(PATIENTS, [{"not_a_field": "x", "fields": raw}])


def test_update_requires_id(patch_live_lookups):
    with pytest.raises(PlanError, match="no 'id'"):
        plan_update_records(PATIENTS, [{"gender": "Male"}])


def test_update_builds_patch_op(patch_live_lookups):
    plan = plan_update_records(PATIENTS, [{"id": "rec-9", "gender": "Male"}])
    (op,) = plan.operations
    assert op.action == "update" and op.existing_uuid == "rec-9"
    assert op.payload["fields"][0]["value"] == {"id": _gender_option_id("Male")}


def test_upsert_requires_lookup_value(patch_live_lookups):
    with pytest.raises(PlanError, match="no 'lookup_value'"):
        plan_upsert_records(PATIENTS, [{"gender": "Male"}])


def test_upsert_builds_op(patch_live_lookups):
    plan = plan_upsert_records(PATIENTS, [{"lookup_value": "Ada", "gender": "Female"}])
    (op,) = plan.operations
    assert op.action == "upsert" and op.kind == "record"
    assert op.parent_object_uuid == PATIENTS
    assert op.payload["lookup_value"] == "Ada"
    assert op.payload["fields"][0]["value"] == {"id": _gender_option_id("Female")}
    assert "oncreate_unarchive" not in op.payload
    assert "onupdate_archived_conflict" not in op.payload


def test_upsert_passes_through_conflict_options(patch_live_lookups):
    plan = plan_upsert_records(
        PATIENTS,
        [{"lookup_value": "Ada", "gender": "Female"}],
        oncreate_unarchive="overwrite",
        onupdate_archived_conflict="overwrite",
    )
    (op,) = plan.operations
    assert op.payload["oncreate_unarchive"] == "overwrite"
    assert op.payload["onupdate_archived_conflict"] == "overwrite"


# ---------------------------------------------------------------------------
# records — archive / unarchive
#
# `DELETE /api/records/{o}/{id}` reaches the same archived, restorable state
# (confirmed live 2026-09-28), so `records archive` is the one CLI path.
# ---------------------------------------------------------------------------


def test_archive_records_plan_one_op_for_many_ids(patch_live_lookups):
    plan = plan_archive_records(PATIENTS, ["a", "b", "a"])
    (op,) = plan.operations
    assert (op.action, op.kind) == ("update", "record_archive")
    assert op.payload == {"record_ids": ["a", "b"], "send_email_notification": False}
    assert op.key == f"{PATIENTS}#a..b"
    # bulk-archive-entity-record lives under /api/custom-objects and takes
    # the object's UUID, not its api_name.
    assert op.parent_object_uuid == PATIENTS_ID
    assert op.preview["record_count"] == 2
    assert "records unarchive" in op.preview["warning"]
    assert plan.summary == f"Archive 2 record(s) from {PATIENTS} in 1 request(s)"


def test_archive_records_plan_chunks_at_boundary(patch_live_lookups):
    ids = [f"r{i}" for i in range(ARCHIVE_CHUNK + 1)]
    plan = plan_archive_records(PATIENTS, ids)
    assert [len(op.payload["record_ids"]) for op in plan.operations] == [
        ARCHIVE_CHUNK,
        1,
    ]
    assert all(op.payload["send_email_notification"] is False for op in plan.operations)
    assert plan.operations[1].key == f"{PATIENTS}#r{ARCHIVE_CHUNK}"
    assert plan.summary.endswith("in 2 request(s)")


def test_archive_records_rejects_empty_ids(patch_live_lookups):
    with pytest.raises(PlanError, match="no record ids"):
        plan_archive_records(PATIENTS, [])


def test_unarchive_records_plan(patch_live_lookups):
    plan = plan_unarchive_records(PATIENTS, ["a", "b"])
    assert [op.action for op in plan.operations] == ["update", "update"]
    assert [op.kind for op in plan.operations] == [
        "record_unarchive",
        "record_unarchive",
    ]
    assert [op.existing_uuid for op in plan.operations] == ["a", "b"]
    assert all(op.parent_object_uuid == PATIENTS for op in plan.operations)


def test_unarchive_records_rejects_empty_ids(patch_live_lookups):
    with pytest.raises(PlanError, match="no record ids"):
        plan_unarchive_records(PATIENTS, [])


# ---------------------------------------------------------------------------
# records — bulk set-field
#
# bulk-change-field-value's ``field_value`` takes the bare wire scalar, not
# the ``{"id": ...}`` dict a regular record write uses — confirmed live
# 2026-07-20 (a wrapped/dict value 400s with "Not a valid string").
# ---------------------------------------------------------------------------


def test_set_field_unwraps_option_id_for_radio(patch_live_lookups):
    obj = load_fixture(f"objects/{PATIENTS}.json")
    radio = next(f for f in obj["fields"] if f["field_type"] == "radio")
    option_id = next(o["id"] for o in radio["options"] if o["name"] == "Email")
    plan = plan_set_field(PATIENTS, ["rec-1", "rec-2"], radio["api_name"], "Email")
    (op,) = plan.operations
    assert op.kind == "record_bulk_field_value"
    assert op.payload["field_id"] == radio["id"]
    assert op.payload["field_value"] == option_id  # bare id, not {"id": ...}
    assert op.payload["record_ids"] == ["rec-1", "rec-2"]
    assert op.payload["field_resolution"] == "overwrite"


def test_set_field_passes_bare_scalar_for_text(patch_live_lookups):
    plan = plan_set_field(PATIENTS, ["rec-1"], "name", "New Name")
    (op,) = plan.operations
    assert op.payload["field_value"] == "New Name"


def test_set_field_rejects_empty_record_ids(patch_live_lookups):
    with pytest.raises(PlanError, match="no record ids"):
        plan_set_field(PATIENTS, [], "name", "x")


def test_set_field_rejects_unknown_resolution(patch_live_lookups):
    with pytest.raises(PlanError, match="field_resolution"):
        plan_set_field(PATIENTS, ["rec-1"], "name", "x", field_resolution="bogus")


@respx.mock
def test_apply_set_field_posts_bulk_change_field_value(patch_live_lookups):
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{PATIENTS_ID}/bulk-change-field-value"
    ).mock(return_value=httpx.Response(200, json={"field_id": "x"}))
    plan = plan_set_field(PATIENTS, ["rec-1"], "name", "New Name")
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.all_ok


# ---------------------------------------------------------------------------
# records — apply dispatch
# ---------------------------------------------------------------------------


@respx.mock
def test_apply_create_record_posts_add(patch_live_lookups):
    route = respx.post(f"{FAKE_BASE_URL}/api/records/{PATIENTS}/add").mock(
        return_value=httpx.Response(200, json={"id": "new-rec"})
    )
    plan = plan_create_records(PATIENTS, [{"name": "Ada"}])
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.results[0].status == "ok"
    assert result.results[0].server_uuid == "new-rec"


@respx.mock
def test_apply_update_record_patches(patch_live_lookups):
    route = respx.patch(f"{FAKE_BASE_URL}/api/records/{PATIENTS}/rec-9").mock(
        return_value=httpx.Response(200, json={"id": "rec-9"})
    )
    plan = plan_update_records(PATIENTS, [{"id": "rec-9", "name": "Ada"}])
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.all_ok


@respx.mock
def test_apply_upsert_record_posts_upsert(patch_live_lookups):
    route = respx.post(f"{FAKE_BASE_URL}/api/records/{PATIENTS}/upsert").mock(
        return_value=httpx.Response(200, json={"id": "rec-9", "action": "updated"})
    )
    plan = plan_upsert_records(PATIENTS, [{"lookup_value": "Ada", "name": "Ada"}])
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    r = result.results[0]
    assert r.status == "ok" and r.action == "upsert"
    assert r.server_uuid == "rec-9"
    assert r.message == "updated"


@respx.mock
def test_apply_archive_records_posts_one_batched_request(patch_live_lookups):
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{PATIENTS_ID}/bulk-archive-entity-record"
    ).mock(return_value=httpx.Response(200, json={"number_archived": 3, "async": True}))
    plan = plan_archive_records(PATIENTS, ["rec-1", "rec-2", "rec-3"])
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {
        "record_ids": ["rec-1", "rec-2", "rec-3"],
        "send_email_notification": False,
    }
    (r,) = result.results
    assert r.status == "ok" and r.action == "update"
    assert r.message == "3 id(s) accepted"


@respx.mock
def test_active_record_ids_reads_every_page_with_names_only():
    route = respx.post(_NAME_SEARCH).mock(
        side_effect=[
            httpx.Response(200, json={"results": [{"id": "r1"}], "next": "p2"}),
            httpx.Response(200, json={"results": [{"id": "r2"}], "next": None}),
        ]
    )
    assert record_tools.active_record_ids(PATIENTS) == ["r1", "r2"]
    assert route.call_count == 2
    assert json.loads(route.calls[0].request.content)["field_names"] == ["name"]
    assert route.calls[1].request.url.params["page"] == "2"
    assert route.calls[1].request.url.params["page_size"] == "500"


@respx.mock
def test_apply_archive_failed_chunk_does_not_stop_later_chunks(patch_live_lookups):
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{PATIENTS_ID}/bulk-archive-entity-record"
    ).mock(
        side_effect=[
            httpx.Response(400, json={"detail": "bad"}),
            httpx.Response(200, json={"number_archived": 1, "async": True}),
        ]
    )
    ids = [f"r{i}" for i in range(ARCHIVE_CHUNK + 1)]
    result = plan_tools.apply_plan(plan_archive_records(PATIENTS, ids))
    assert route.call_count == 2
    assert [r.status for r in result.results] == ["failed", "ok"]
    assert result.results[0].key == f"{PATIENTS}#r0..r{ARCHIVE_CHUNK - 1}"


@respx.mock
def test_apply_rejects_record_delete_from_an_old_saved_plan(patch_live_lookups):
    op = plan_tools.PlanOperation(
        action="delete",
        kind="record",
        key=f"{PATIENTS}#rec-9",
        existing_uuid="rec-9",
        parent_object_uuid=PATIENTS,
    )
    result = plan_tools.apply_plan(plan_tools.Plan.build("testenv", "x", [op]))
    (r,) = result.results
    assert r.status == "failed" and "unsupported record action" in (r.message or "")


@respx.mock
def test_apply_unarchive_record_patches(patch_live_lookups):
    route = respx.patch(f"{FAKE_BASE_URL}/api/records/{PATIENTS}/rec-9/unarchive").mock(
        return_value=httpx.Response(200, json={"id": "rec-9"})
    )
    plan = plan_unarchive_records(PATIENTS, ["rec-9"])
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.all_ok


# ---------------------------------------------------------------------------
# fields — delete + options
# ---------------------------------------------------------------------------


def _mock_gender_references() -> respx.Route:
    return respx.get(
        f"{FAKE_BASE_URL}/api/references/custom-objects/{PATIENTS_ID}"
        f"/fields/{_gender_field_id()}"
    ).respond(json=load_fixture("references/field_used.json"))


@respx.mock
def test_plan_delete_field(patch_live_lookups):
    _mock_gender_references()
    plan = plan_delete_field(PATIENTS, "gender")
    (op,) = plan.operations
    assert op.action == "delete" and op.kind == "field"
    assert op.existing_uuid == _gender_field_id()
    assert op.parent_object_uuid == PATIENTS_ID
    assert op.preview["used_by"] == (
        "messages: 1 (Lead follow-up with merge {{ entity); "
        "automations: 2 (Route leads by owner, Escalate unowned leads); "
        "filter groups: 1 (My Records); records with a value: 1"
        " — run `kizen fields where-used patients gender` for the list"
    )


def test_plan_add_options_skips_existing(patch_live_lookups):
    plan = plan_add_field_options(PATIENTS, "gender", ["Female", "Nonbinary"])
    actions = {op.preview["option"]: op.action for op in plan.operations}
    assert actions == {"Female": "skip", "Nonbinary": "create"}


def test_plan_add_options_rejects_non_option_field(patch_live_lookups):
    with pytest.raises(PlanError, match="no options"):
        plan_add_field_options(PATIENTS, "name", ["X"])


def test_plan_remove_option_without_remap(patch_live_lookups):
    plan = plan_remove_field_option(PATIENTS, "gender", "Other")
    (op,) = plan.operations
    assert op.action == "delete" and op.kind == "field_option"
    assert op.existing_uuid == _gender_option_id("Other")
    assert "remap_to" not in op.payload
    assert op.payload["field_id"] == _gender_field_id()


def test_plan_remove_option_with_remap(patch_live_lookups):
    plan = plan_remove_field_option(PATIENTS, "gender", "Other", remap_to="Unknown")
    (op,) = plan.operations
    assert op.payload["remap_to"] == _gender_option_id("Unknown")


@respx.mock
def test_apply_add_option_posts(patch_live_lookups):
    fid = _gender_field_id()
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{PATIENTS_ID}/fields/{fid}/options"
    ).mock(return_value=httpx.Response(201, json={"id": "opt-new"}))
    plan = plan_add_field_options(PATIENTS, "gender", ["Nonbinary"])
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.all_ok


@respx.mock
def test_apply_remove_option_deletes(patch_live_lookups):
    fid = _gender_field_id()
    oid = _gender_option_id("Other")
    route = respx.delete(
        f"{FAKE_BASE_URL}/api/custom-objects/{PATIENTS_ID}/fields/{fid}/options/{oid}"
    ).mock(return_value=httpx.Response(204))
    plan = plan_remove_field_option(PATIENTS, "gender", "Other")
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.all_ok


@respx.mock
def test_apply_remove_option_with_remap_posts_replace(patch_live_lookups):
    fid = _gender_field_id()
    oid = _gender_option_id("Other")
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{PATIENTS_ID}/fields/{fid}/options/{oid}/replace"
    ).mock(return_value=httpx.Response(200, json={"id": "opt-keep"}))
    plan = plan_remove_field_option(PATIENTS, "gender", "Other", remap_to="Unknown")
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.all_ok


@respx.mock
def test_apply_delete_field_deletes(patch_live_lookups):
    fid = _gender_field_id()
    route = respx.delete(
        f"{FAKE_BASE_URL}/api/custom-objects/{PATIENTS_ID}/fields/{fid}"
    ).mock(return_value=httpx.Response(204))
    _mock_gender_references()
    plan = plan_delete_field(PATIENTS, "gender")
    result = plan_tools.apply_plan(plan)
    assert route.call_count == 1
    assert result.all_ok


# ---------------------------------------------------------------------------
# kizen records — input guards exit 2 before any planner runs
# ---------------------------------------------------------------------------

runner = CliRunner()


@pytest.fixture
def planners_must_not_run(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("planner was called")

    for name in (
        "plan_create_records",
        "plan_update_records",
        "plan_upsert_records",
        "plan_archive_records",
        "plan_set_field",
    ):
        monkeypatch.setattr(records_write.record_planners, name, refuse)


@pytest.fixture
def stdin_is_a_tty(monkeypatch):
    # CliRunner swaps sys.stdin for a pipe during invoke, so patch the name
    # records_write reads it through.
    monkeypatch.setattr(
        records_write,
        "sys",
        SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: True)),
    )


def _stderr(result) -> str:
    return " ".join(re.sub(r"\x1b\[[0-9;]*m|│", "", result.stderr).split())


@pytest.mark.parametrize(
    "argv, error",
    [
        (
            ["create", PATIENTS, "--field", "name=x", "--spec-file", "r.csv"],
            "pass --field or --spec-file, not both",
        ),
        (
            ["update", PATIENTS, UUID, "--field", "name=x", "--spec-file", "r.csv"],
            "pass a record UUID or --spec-file, not both",
        ),
        (["update", PATIENTS, UUID], "give at least one --field to change"),
        (["update", PATIENTS, "--field", "name=x"], "--field needs a record UUID"),
        (
            ["upsert", PATIENTS, "Acme", "--field", "name=x", "--spec-file", "r.csv"],
            "pass a lookup_value or --spec-file, not both",
        ),
        (["upsert", PATIENTS, "Acme"], "give at least one --field to set"),
        (["upsert", PATIENTS, "--field", "name=x"], "--field needs a lookup_value"),
        (
            ["set-field", PATIENTS, "--field", "name", "--value", "x"],
            "pass at least one record UUID",
        ),
    ],
    ids=lambda v: " ".join(v[:3]) if isinstance(v, list) else None,
)
def test_records_guard_exits_2(planners_must_not_run, argv, error):
    result = runner.invoke(cli.app, ["records", *argv])
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert _stderr(result).startswith(f"error: {error}")


@pytest.mark.parametrize(
    "argv",
    [["create", PATIENTS], ["archive", PATIENTS]],
    ids=["create", "archive"],
)
def test_records_with_no_input_on_a_tty_exits_2(
    planners_must_not_run, stdin_is_a_tty, argv
):
    result = runner.invoke(cli.app, ["records", *argv])
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert _stderr(result).startswith("error: no records provided.")


@pytest.mark.parametrize("flag", ["novalue", "=x"])
def test_field_flag_without_name_and_value_is_a_usage_error(
    planners_must_not_run, flag
):
    result = runner.invoke(cli.app, ["records", "create", PATIENTS, "--field", flag])
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert f"--field must be name=value (got '{flag}')" in _stderr(result)
    assert "error:" not in result.stderr


def test_field_flag_decodes_json_literals_and_keeps_bad_json_as_text(monkeypatch):
    seen = []

    def plan_create_records(object_api_name, records):
        seen.append((object_api_name, records))
        return Plan.build(env="testenv", summary="t", operations=[])

    monkeypatch.setattr(
        records_write.record_planners, "plan_create_records", plan_create_records
    )
    result = runner.invoke(
        cli.app,
        [
            "records",
            "create",
            PATIENTS,
            "--field",
            'tags=["a","b"]',
            "--field",
            "note={oops",
            "--dry-run",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen == [(PATIENTS, [{"tags": ["a", "b"], "note": "{oops"}])]


@pytest.mark.parametrize(
    "fields",
    [[], ["--field", "name=x", "--field", "tags=a"]],
    ids=["no field", "two fields"],
)
def test_set_field_takes_exactly_one_field(planners_must_not_run, fields):
    result = runner.invoke(cli.app, ["records", "set-field", PATIENTS, UUID, *fields])
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert _stderr(result).startswith(
        "error: pass exactly one --field api_name=value; "
        "use `records update --spec-file` to change several fields."
    )


@pytest.mark.parametrize(
    "flags",
    [["--field", 'tags=["A","B"]'], ["--field", "tags", "--value", '["A","B"]']],
    ids=["field key=value", "old --value"],
)
def test_set_field_decodes_a_json_list_value(monkeypatch, flags):
    seen = []

    def plan_set_field(object_api_name, ids, field, value, field_resolution):
        seen.append((object_api_name, ids, field, value, field_resolution))
        return Plan.build(env="testenv", summary="t", operations=[])

    monkeypatch.setattr(records_write.record_planners, "plan_set_field", plan_set_field)
    result = runner.invoke(
        cli.app,
        ["records", "set-field", PATIENTS, UUID, *flags, "--dry-run", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert seen == [(PATIENTS, [UUID], "tags", ["A", "B"], "overwrite")]


def _planned_fields(result) -> list[dict]:
    assert result.exit_code == 0, result.output
    plan = json.loads(result.stdout)
    return [op["payload"]["fields"] for op in plan["operations"]]


def test_update_empty_field_flag_plans_null(patch_live_lookups):
    result = runner.invoke(
        cli.app,
        ["records", "update", PATIENTS, UUID, "-f", "gender=", "--dry-run", "--json"],
    )
    assert _planned_fields(result) == [[{"name": "gender", "value": None}]]


def test_set_field_empty_field_flag_plans_null(patch_live_lookups):
    result = runner.invoke(
        cli.app,
        [
            "records",
            "set-field",
            PATIENTS,
            UUID,
            "-f",
            "gender=",
            "--dry-run",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    (op,) = json.loads(result.stdout)["operations"]
    assert op["payload"]["field_value"] is None


def test_json_spec_skips_empty_strings_and_keeps_null(patch_live_lookups, tmp_path):
    spec = tmp_path / "rows.json"
    spec.write_text(
        json.dumps([{"id": UUID, "name": "Ada", "gender": "", "race": None}])
    )
    result = runner.invoke(
        cli.app,
        [
            "records",
            "update",
            PATIENTS,
            "--spec-file",
            str(spec),
            "--dry-run",
            "--json",
        ],
    )
    assert _planned_fields(result) == [
        [{"name": "name", "value": "Ada"}, {"name": "race", "value": None}]
    ]


@pytest.mark.parametrize(
    "verb, row, error",
    [
        ("create", {"name": "", "gender": " "}, "record #1 has no field values to set"),
        ("update", {"id": UUID, "gender": ""}, f"record '{UUID}' has no field values"),
        ("upsert", {"lookup_value": "Ada", "gender": ""}, "record #1 has no field"),
    ],
)
def test_json_row_of_only_blanks_is_refused(
    patch_live_lookups, tmp_path, verb, row, error
):
    spec = tmp_path / "rows.json"
    spec.write_text(json.dumps([row]))
    result = runner.invoke(
        cli.app,
        ["records", verb, PATIENTS, "--spec-file", str(spec), "--dry-run", "--json"],
    )
    assert result.exit_code != 0
    assert error in result.output + result.stderr


def test_import_passes_json_empty_strings_through(monkeypatch, tmp_path):
    seen = []

    def plan_import_records(object_api_name, records, mode, resolution, timeout):
        seen.append(records)
        return Plan.build(env="testenv", summary="t", operations=[])

    monkeypatch.setattr(
        records_write.record_planners, "plan_import_records", plan_import_records
    )
    rows = [{"name": "A", "city": "X"}, {"name": "B", "city": ""}]
    spec = tmp_path / "rows.json"
    spec.write_text(json.dumps(rows))
    result = runner.invoke(
        cli.app,
        ["records", "import", PATIENTS, "--spec-file", str(spec), "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert seen == [rows]


def test_archive_reads_ids_from_a_json_spec_with_blanks(monkeypatch, tmp_path):
    seen = []

    def plan_archive_records(object_api_name, ids):
        seen.append(ids)
        return Plan.build(env="testenv", summary="t", operations=[])

    monkeypatch.setattr(
        records_write.record_planners, "plan_archive_records", plan_archive_records
    )
    spec = tmp_path / "rows.json"
    spec.write_text(json.dumps([{"id": UUID, "name": ""}]))
    result = runner.invoke(
        cli.app,
        ["records", "archive", PATIENTS, "--spec-file", str(spec), "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert seen == [[UUID]]
