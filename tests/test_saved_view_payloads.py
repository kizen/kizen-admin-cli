"""Golden tests for the saved-view plan builders — filter groups, quick
filters, and column templates, the three per-object resources under
``/api/custom-objects/{object_pk}/{filter-groups,quick-filters,columns}``
(see ``kizen docs show saved-views``). Modeled on
``test_dashboard_layout_payloads.py`` (same shared-sharing-block shape) and
``test_form_payloads.py`` (spec-in / payload-out golden style).

Quirks pinned here, from ``docs/specs/saved-views.md``'s wire-format section:

  * ``owner`` is omitted from the payload entirely when unset, never sent as
    ``null`` — the API 500s on ``owner: null`` for quick filters/columns.
  * A filter group's ``config`` renders through the same ``{"and", "query":
    [...], "invalid"}`` shape as an automation condition step's
    ``filter_config`` (the DSL is shared across surfaces — see
    ``docs/filters.md``); a raw ``{"query": [...]}`` dict is accepted too and
    merely normalized.
  * A quick filter's ``filters`` is a chip list (``quick_filter_settings``),
    not a query — the shape the UI POSTs.
  * ``sharing_settings`` defaults via ``default_sharing_settings()`` when
    unset — private, no all-team access, Admin role as admin, the UI's save
    dialog default — for all three, and a template's ``{id, display_name}``
    shape is normalized to bare UUIDs on write — the same helpers dashboards
    use.
  * Update ops diff against live state field-by-field and emit ``skip`` (not
    a no-op PATCH) when nothing changed.
  * ``owner``'s *read* shape expands to ``{id, display_name}``; writes take
    a bare id (``_unwrap_owner``).
  * apply-to-* dispatch: quick filters take roles/users; columns take
    roles/users/permission_groups. Filter groups have no apply endpoint.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import respx

from kizen_builder import filtering
from kizen_builder.tools import dashboards as dash_tools
from kizen_builder.tools import plans as plan_tools
from kizen_builder.tools.planners import saved_views as sv_planners
from kizen_builder.tools.plans import Plan, PlanError, PlanOperation
from tests.conftest import FAKE_BASE_URL, load_fixture

# patients object id, from tests/fixtures/objects/patients.json — reused
# rather than inventing a new fixture, same object the automation-payload
# filter-DSL tests already exercise.
OBJ_ID = "ceed733b-9dd9-4bf9-8c52-8ba1ac41da45"
MRN_FIELD_ID = "db489b3e-a880-41f7-90b9-312b8cfdd02b"

ADMIN_ID = "00000000-0000-4000-8000-0000000000ad"
FG_ID = "00000000-0000-4000-8000-000000000fb1"
QF_ID = "00000000-0000-4000-8000-000000000qf1"
CT_ID = "00000000-0000-4000-8000-000000000ct1"


def _default_sharing() -> dict:
    """A team-visible sharing block, as a live read of a shared view returns."""
    return {
        "private": False,
        "all_team_members": 1,
        "roles": {"view": [], "edit": [], "admin": [ADMIN_ID]},
        "team_members": {"view": [], "edit": [], "admin": []},
    }


# What a new saved view gets when its spec has no sharing: the UI save
# dialog's default. Written out literally so a change to the shared helper
# shows up here.
UI_DEFAULT_SHARING = {
    "private": True,
    "all_team_members": 0,
    "roles": {"view": [], "edit": [], "admin": [ADMIN_ID]},
    "team_members": {"view": [], "edit": [], "admin": []},
}


@pytest.fixture
def no_existing_views(monkeypatch):
    """Baseline for create-path tests: 'patients' resolves to OBJ_ID, no
    saved view with the target name exists yet, and the real default sharing
    is built without a live admin-role lookup."""
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda api_name: OBJ_ID)
    monkeypatch.setattr(sv_planners, "list_saved_views", lambda *a, **k: [])
    monkeypatch.setattr(dash_tools, "admin_role_id", lambda: ADMIN_ID)


@pytest.fixture
def filter_schema():
    """Serve filtering-DSL schema lookups from the patients fixture.

    Same pattern as test_automation_payloads.py's ``patients_filter_schema``
    — module-local, not added to conftest.py per the task's no-shared-fixture
    rule.
    """
    patients = load_fixture("objects/patients.json")

    class _Schema:
        def custom_object(self, api_name):
            return {"id": patients["id"], "name": api_name}

        def get_field(self, obj_id, name):
            for f in patients["fields"]:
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


def _existing(kind_key: str, **overrides) -> dict:
    """A find_saved_view()-shaped detail record, defaults matching a
    freshly-created resource of the given wire key ('config'/'filters'/
    'configuration_json')."""
    base = {
        "id": FG_ID,
        "name": "Big deals",
        kind_key: {},
        "owner": None,
        "sharing_settings": _default_sharing(),
    }
    if kind_key == "config":
        base["hidden"] = False
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Filter groups — create
# ---------------------------------------------------------------------------


def test_create_filter_group_minimal_payload(no_existing_views):
    plan = sv_planners.plan_create_filter_group("patients", {"name": "Big deals"})
    (op,) = plan.operations
    assert op.kind == "filter_group" and op.action == "create"
    assert op.key == "patients.Big deals"
    assert op.parent_object_uuid == OBJ_ID
    assert op.payload == {
        "name": "Big deals",
        "config": {},
        "hidden": False,
        "sharing_settings": UI_DEFAULT_SHARING,
    }
    assert "owner" not in op.payload


def test_new_filter_group_without_sharing_starts_private_like_the_ui(
    no_existing_views,
):
    plan = sv_planners.plan_create_filter_group("patients", {"name": "Big deals"})
    sharing = plan.operations[0].payload["sharing_settings"]
    assert sharing["private"] is True
    assert sharing["all_team_members"] == 0
    assert sharing["roles"]["admin"] == [ADMIN_ID]


def test_create_filter_group_includes_owner_when_set(no_existing_views):
    plan = sv_planners.plan_create_filter_group(
        "patients", {"name": "X", "owner": "user-1"}
    )
    (op,) = plan.operations
    assert op.payload["owner"] == "user-1"


def test_create_filter_group_renders_filter_spec_via_dsl(
    no_existing_views, filter_schema
):
    plan = sv_planners.plan_create_filter_group(
        "patients",
        {
            "name": "MRN filter",
            "config": {"all": [{"field": "mrn", "op": "=", "value": "A-1"}]},
        },
    )
    (op,) = plan.operations
    cfg = op.payload["config"]
    assert cfg["invalid"] is False
    assert cfg["query"][0]["id"] == "query-0"
    (clause,) = cfg["query"][0]["filters"]
    assert clause["field"] == f'"custom"::{MRN_FIELD_ID}'
    assert clause["value"] == "A-1"


def test_create_filter_group_compiles_a_stage_time_op(no_existing_views):
    from tests.filter_stub import StubClient

    filtering.set_default_client(StubClient())
    try:
        plan = sv_planners.plan_create_filter_group(
            "patients",
            {
                "name": "Stuck in Stage 1",
                "config": {
                    "all": [
                        {"field": "stage", "op": "=", "value": "Stage 1"},
                        {
                            "field": "stage",
                            "op": "time_in_stage",
                            "value": "Stage 1",
                            "more_than": 7,
                        },
                    ]
                },
            },
        )
    finally:
        filtering.set_default_client(None)
    (op,) = plan.operations
    _, clause = op.payload["config"]["query"][0]["filters"]
    assert clause == {
        "type": "fields_v2",
        "subtype": "non_custom",
        "field": "stage",
        "overwrite": {"type": "stage"},
        "condition": "time_in_stage",
        "value": "a82570ce-c4e4-4548-bbb7-8b77f94bbb9a",
        "comparison_condition": ">",
        "comparison_value": "7",
        "comparison_type": "days",
    }


def test_create_filter_group_compiles_a_relative_date_op(no_existing_views):
    from tests.filter_stub import StubClient

    filtering.set_default_client(StubClient())
    try:
        plan = sv_planners.plan_create_filter_group(
            "patients",
            {
                "name": "Not closed this week",
                "config": {
                    "all": [
                        {"field": "fdate", "op": "not_within_past", "days": 7},
                    ]
                },
            },
        )
    finally:
        filtering.set_default_client(None)
    (op,) = plan.operations
    (clause,) = op.payload["config"]["query"][0]["filters"]
    assert clause == {
        "type": "fields_v2",
        "subtype": "custom",
        "field": '"custom"::53a730c8-851b-4421-bbe7-cd4004ac052e',
        "condition": "!between",
        "value": {"unit": "days", "anchor": "now", "offset": "7", "direction": "past"},
    }


def test_create_filter_group_invalid_filter_spec_raises(
    no_existing_views, filter_schema
):
    with pytest.raises(PlanError, match="invalid filter spec"):
        sv_planners.plan_create_filter_group(
            "patients", {"name": "Bad", "config": {"all": []}}
        )


def test_create_filter_group_raw_filter_config_normalized(no_existing_views):
    raw = {
        "query": [
            {"filters": [{"field": "name", "condition": "=", "value": "x"}]},
        ]
    }
    plan = sv_planners.plan_create_filter_group(
        "patients", {"name": "Raw", "config": raw}
    )
    (op,) = plan.operations
    cfg = op.payload["config"]
    assert cfg["query"][0]["id"] == "query-0"


def test_create_filter_group_invalid_raw_config_raises(no_existing_views):
    raw = {"query": [{"filters": [{"condition": "is_blank", "value": None}]}]}
    with pytest.raises(PlanError, match="invalid filter config"):
        sv_planners.plan_create_filter_group("patients", {"name": "Bad", "config": raw})


def test_create_filter_group_object_not_found(monkeypatch):
    def _raise(_api_name):
        raise LookupError("no such object")

    monkeypatch.setattr(sv_planners, "resolve_object_id", _raise)
    with pytest.raises(PlanError, match="not found"):
        sv_planners.plan_create_filter_group("bogus", {"name": "X"})


def test_create_filter_group_collision_raises(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "list_saved_views",
        lambda *a, **k: [{"id": FG_ID, "name": "Big deals"}],
    )
    with pytest.raises(PlanError, match="already exists"):
        sv_planners.plan_create_filter_group("patients", {"name": "Big deals"})


def test_create_filter_group_normalizes_template_sharing(no_existing_views):
    sharing = {
        "private": False,
        "all_team_members": 1,
        "roles": {
            "view": [],
            "edit": [],
            "admin": [{"id": ADMIN_ID, "display_name": "Admin"}],
        },
        "team_members": {"view": [], "edit": [], "admin": []},
    }
    plan = sv_planners.plan_create_filter_group(
        "patients", {"name": "X", "sharing_settings": sharing}
    )
    (op,) = plan.operations
    assert op.payload["sharing_settings"]["roles"]["admin"] == [ADMIN_ID]


def test_create_filter_group_hidden_flag(no_existing_views):
    plan = sv_planners.plan_create_filter_group(
        "patients", {"name": "Hidden one", "hidden": True}
    )
    (op,) = plan.operations
    assert op.payload["hidden"] is True
    assert op.preview["hidden"] is True


# ---------------------------------------------------------------------------
# Filter groups — update
# ---------------------------------------------------------------------------


def test_update_filter_group_diffs_name(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("config")
    )
    plan = sv_planners.plan_update_filter_group(
        "patients", "Big deals", {"name": "Bigger deals"}
    )
    (op,) = plan.operations
    assert op.action == "update"
    assert op.payload == {"name": "Bigger deals"}
    assert op.existing_uuid == FG_ID
    assert op.parent_object_uuid == OBJ_ID


def test_update_filter_group_diffs_config(monkeypatch, filter_schema):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("config")
    )
    changes = {"config": {"all": [{"field": "mrn", "op": "=", "value": "A-2"}]}}
    plan = sv_planners.plan_update_filter_group("patients", "Big deals", changes)
    (op,) = plan.operations
    assert op.action == "update"
    assert "config" in op.payload
    assert op.payload["config"]["query"][0]["filters"][0]["value"] == "A-2"


def test_update_filter_group_diffs_hidden(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("config")
    )
    plan = sv_planners.plan_update_filter_group(
        "patients", "Big deals", {"hidden": True}
    )
    (op,) = plan.operations
    assert op.payload == {"hidden": True}


def test_update_filter_group_diffs_owner_unwraps_read_shape(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    existing = _existing("config", owner={"id": "user-1", "display_name": "Bob"})
    monkeypatch.setattr(sv_planners, "find_saved_view", lambda *a, **k: existing)

    # Same owner (unwrapped) -> no change.
    plan = sv_planners.plan_update_filter_group(
        "patients", "Big deals", {"owner": "user-1"}
    )
    (op,) = plan.operations
    assert op.action == "skip"

    # Different owner -> diffed and included, as the bare id.
    plan2 = sv_planners.plan_update_filter_group(
        "patients", "Big deals", {"owner": "user-2"}
    )
    (op2,) = plan2.operations
    assert op2.payload == {"owner": "user-2"}


def test_update_filter_group_diffs_sharing_settings(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("config")
    )
    changes = {
        "sharing_settings": {
            "private": True,
            "all_team_members": 0,
            "roles": {"view": [], "edit": [], "admin": [ADMIN_ID]},
            "team_members": {"view": [], "edit": [], "admin": []},
        }
    }
    plan = sv_planners.plan_update_filter_group("patients", "Big deals", changes)
    (op,) = plan.operations
    assert op.payload["sharing_settings"]["private"] is True


def test_update_filter_group_no_changes_is_skip(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("config")
    )
    plan = sv_planners.plan_update_filter_group(
        "patients", "Big deals", {"name": "Big deals", "hidden": False}
    )
    (op,) = plan.operations
    assert op.action == "skip"
    assert plan.summary.startswith("No changes")


def test_update_filter_group_not_found_raises(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)

    def _raise(*a, **k):
        raise LookupError("no saved view named 'Nope' on 'patients'")

    monkeypatch.setattr(sv_planners, "find_saved_view", _raise)
    with pytest.raises(PlanError, match="no saved view named"):
        sv_planners.plan_update_filter_group("patients", "Nope", {"name": "Y"})


# ---------------------------------------------------------------------------
# Filter groups — delete
# ---------------------------------------------------------------------------


def test_delete_filter_group(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("config")
    )
    plan = sv_planners.plan_delete_filter_group("patients", "Big deals")
    (op,) = plan.operations
    assert op.action == "delete" and op.kind == "filter_group"
    assert op.existing_uuid == FG_ID
    assert op.parent_object_uuid == OBJ_ID


# ---------------------------------------------------------------------------
# Quick filters — create/update/delete ("filters" holds chips, not a query)
# ---------------------------------------------------------------------------

PATIENT_FIRST_NAME_ID = "107925a9-19f0-41b5-8f44-28badfa44e58"
ENCOUNTERS_REL_ID = "b69f1a9c-3f3b-4c4d-9989-60a83373c0e8"
ENCOUNTER_CLASS_ID = "4e83924c-3c21-450b-8bbc-5e99d72f5501"


@pytest.fixture
def live_objects(monkeypatch):
    """Serve get_object() from the patients/encounters fixtures, with the
    ``relation_target`` the real read adds."""
    objs = {
        name: load_fixture(f"objects/{name}.json")
        for name in ("patients", "encounters")
    }
    for f in objs["patients"]["fields"]:
        f["relation_target"] = (f.get("relation") or {}).get(
            "related_object_object_name"
        )
    monkeypatch.setattr(sv_planners, "get_object", lambda api_name: objs[api_name])


def test_create_quick_filter_minimal_payload(no_existing_views, live_objects):
    plan = sv_planners.plan_create_quick_filter("patients", {"name": "Open"})
    (op,) = plan.operations
    assert op.kind == "quick_filter" and op.action == "create"
    assert op.payload == {
        "name": "Open",
        "filters": {"quick_filter_settings": [], "quick_filtering_facets": False},
        "filter_count": 0,
        # The UI's save-modal default: private, no all-team access, Admin admin.
        "sharing_settings": UI_DEFAULT_SHARING,
    }
    assert "owner" not in op.payload


def test_create_quick_filter_builds_chips_like_the_ui(no_existing_views, live_objects):
    """Same shape the UI POSTs: a plain field chip, an "Is In Group(s)"
    relationship chip and a related-field relationship chip."""
    plan = sv_planners.plan_create_quick_filter(
        "patients",
        {
            "name": "Front desk",
            "chips": [
                "patient_first_name",
                "encounters:in_groups",
                "encounters:encounter_class",
            ],
        },
    )
    (op,) = plan.operations
    settings = op.payload["filters"]["quick_filter_settings"]
    for s in settings:
        uuid.UUID(s.pop("id"))
    assert settings == [
        {"fieldId": PATIENT_FIRST_NAME_ID, "label": "First Name"},
        {
            "fieldId": ENCOUNTERS_REL_ID,
            "relatedObjectFieldId": "in_groups",
            "label": "Encounters Groups",
        },
        {
            "fieldId": ENCOUNTERS_REL_ID,
            "relatedObjectFieldId": ENCOUNTER_CLASS_ID,
            "label": "Encounters: Encounter Class",
        },
    ]
    assert op.payload["filters"]["quick_filtering_facets"] is False
    assert op.payload["filter_count"] == 3


@pytest.mark.parametrize(
    ("chip", "match"),
    [
        ("nope", "no field 'nope' on 'patients'"),
        ("mrn:in_groups", "only relationship fields"),
        ("encounters:nope", "no field 'nope' on 'encounters'"),
    ],
)
def test_create_quick_filter_rejects_bad_chips(
    no_existing_views, live_objects, chip, match
):
    with pytest.raises(PlanError, match=match):
        sv_planners.plan_create_quick_filter("patients", {"name": "X", "chips": [chip]})


def test_create_quick_filter_collision_raises(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "list_saved_views",
        lambda *a, **k: [{"id": QF_ID, "name": "Open"}],
    )
    with pytest.raises(PlanError, match="already exists"):
        sv_planners.plan_create_quick_filter("patients", {"name": "Open"})


def _existing_chips() -> dict:
    return {
        "quick_filter_settings": [
            {
                "id": "36061311-ca15-4b76-8918-5fee12043efe",
                "fieldId": PATIENT_FIRST_NAME_ID,
                "label": "First Name",
            }
        ],
        "quick_filtering_facets": False,
    }


def test_update_quick_filter_replaces_chips_and_keeps_known_ids(
    monkeypatch, live_objects
):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing("filters", filters=_existing_chips()),
    )
    plan = sv_planners.plan_update_quick_filter(
        "patients", "Open", {"chips": ["patient_first_name", "encounters:in_groups"]}
    )
    (op,) = plan.operations
    assert op.action == "update"
    first, groups = op.payload["filters"]["quick_filter_settings"]
    assert first["id"] == "36061311-ca15-4b76-8918-5fee12043efe"
    assert groups["relatedObjectFieldId"] == "in_groups"
    assert op.payload["filter_count"] == 2
    assert op.preview["diff"] == {
        "chips": "['First Name'] → ['First Name', 'Encounters Groups']"
    }


def test_update_quick_filter_same_chips_is_skip(monkeypatch, live_objects):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing("filters", filters=_existing_chips()),
    )
    plan = sv_planners.plan_update_quick_filter(
        "patients", "Open", {"chips": ["patient_first_name"], "facets": False}
    )
    (op,) = plan.operations
    assert op.action == "skip"


def test_update_quick_filter_facets_only_keeps_chips(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing("filters", filters=_existing_chips()),
    )
    plan = sv_planners.plan_update_quick_filter("patients", "Open", {"facets": True})
    (op,) = plan.operations
    assert op.payload["filters"] == dict(_existing_chips(), quick_filtering_facets=True)
    assert op.payload["filter_count"] == 1


def test_update_quick_filter_replaces_a_query_blob(monkeypatch, live_objects):
    """Templates saved by older CLI versions hold a filter query in
    ``filters``; setting chips overwrites it."""
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing(
            "filters", filters={"and": True, "query": [], "invalid": False}
        ),
    )
    plan = sv_planners.plan_update_quick_filter(
        "patients", "Open", {"chips": ["patient_first_name"]}
    )
    (op,) = plan.operations
    assert set(op.payload["filters"]) == {
        "quick_filter_settings",
        "quick_filtering_facets",
    }


def test_update_quick_filter_no_changes_is_skip(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("filters")
    )
    plan = sv_planners.plan_update_quick_filter(
        "patients", "Open", {"name": "Big deals"}
    )
    (op,) = plan.operations
    assert op.action == "skip"


def test_update_quick_filter_not_found_raises(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)

    def _raise(*a, **k):
        raise LookupError("no saved view named 'Nope' on 'patients'")

    monkeypatch.setattr(sv_planners, "find_saved_view", _raise)
    with pytest.raises(PlanError, match="no saved view named"):
        sv_planners.plan_update_quick_filter("patients", "Nope", {"name": "Y"})


def _live_sample_sharing() -> dict:
    """A quick filter's sharing block as GET returns it (read shape)."""
    return {
        "private": True,
        "all_team_members": 3,
        "roles": {
            "view": [],
            "edit": [],
            "admin": [{"id": ADMIN_ID, "display_name": "Admin"}],
        },
        "team_members": {
            "view": [],
            "edit": [],
            "admin": [{"id": OWNER_ID, "display_name": "Owner"}],
        },
    }


OWNER_ID = "d8a58788-8131-40f1-a36f-43af2d2075d4"
SALES_ROLE_ID = "00000000-0000-4000-8000-0000000005a1"
OTHER_USER_ID = "00000000-0000-4000-8000-0000000000b2"


@pytest.fixture
def sample_qf(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing(
            "filters",
            id=QF_ID,
            owner={"id": OWNER_ID, "display_name": "Owner"},
            sharing_settings=_live_sample_sharing(),
        ),
    )
    monkeypatch.setattr(sv_planners, "admin_role_id", lambda: ADMIN_ID)


def test_share_quick_filter_same_access_is_skip(sample_qf):
    """The read shape ({id, display_name}) must not count as a change."""
    plan = sv_planners.plan_share_quick_filter(
        "patients", "Open", all_level="admin", roles={ADMIN_ID: "admin"}
    )
    (op,) = plan.operations
    assert op.action == "skip"


def test_share_quick_filter_changes_only_what_is_passed(sample_qf):
    plan = sv_planners.plan_share_quick_filter(
        "patients",
        "Open",
        private=False,
        all_level="view",
        roles={SALES_ROLE_ID: "edit"},
        users={OTHER_USER_ID: "view"},
    )
    (op,) = plan.operations
    assert op.action == "update" and op.existing_uuid == QF_ID
    assert op.payload == {
        "sharing_settings": {
            "private": False,
            "all_team_members": 1,
            "roles": {"view": [], "edit": [SALES_ROLE_ID], "admin": [ADMIN_ID]},
            "team_members": {
                "view": [OTHER_USER_ID],
                "edit": [],
                "admin": [OWNER_ID],
            },
        }
    }
    assert op.preview["diff"] == {
        "sharing.private": "True → False",
        "sharing.all_team_members": "3 → 1",
        "sharing.roles.edit": f"[] → ['{SALES_ROLE_ID}']",
        "sharing.team_members.view": f"[] → ['{OTHER_USER_ID}']",
    }


def test_share_quick_filter_removing_an_absent_role_is_skip(sample_qf):
    plan = sv_planners.plan_share_quick_filter(
        "patients", "Open", roles={SALES_ROLE_ID: "none"}
    )
    (op,) = plan.operations
    assert op.action == "skip"


@pytest.mark.parametrize(
    ("grants", "match"),
    [
        ({"roles": {ADMIN_ID: "edit"}}, "Admin role already has admin"),
        ({"roles": {ADMIN_ID: "none"}}, "Admin role already has admin"),
        ({"users": {OWNER_ID: "view"}}, "owner already has admin"),
        ({"users": {OWNER_ID: "none"}}, "owner already has admin"),
    ],
)
def test_share_quick_filter_keeps_admin_role_and_owner_at_admin(
    sample_qf, grants, match
):
    with pytest.raises(PlanError, match=match):
        sv_planners.plan_share_quick_filter("patients", "Open", **grants)


def test_share_quick_filter_requires_a_change():
    with pytest.raises(PlanError, match="at least one"):
        sv_planners.plan_share_quick_filter("patients", "Open")


def test_delete_quick_filter(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("filters")
    )
    plan = sv_planners.plan_delete_quick_filter("patients", "Open")
    (op,) = plan.operations
    assert op.action == "delete" and op.kind == "quick_filter"
    assert op.existing_uuid == FG_ID


# ---------------------------------------------------------------------------
# Quick filters — apply-to-roles / apply-to-users
# ---------------------------------------------------------------------------


def test_apply_quick_filter_requires_a_target():
    with pytest.raises(PlanError, match="at least one"):
        sv_planners.plan_apply_quick_filter("patients", "Open", None, None)


def test_apply_quick_filter_roles_and_users(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("filters", id=QF_ID)
    )
    plan = sv_planners.plan_apply_quick_filter(
        "patients", "Open", role_ids=["r1"], user_ids=["u1"]
    )
    roles_op, users_op = plan.operations
    assert roles_op.payload == {"target": "roles", "ids": ["r1"]}
    assert roles_op.existing_uuid == QF_ID
    assert roles_op.key.endswith(".roles")
    assert users_op.payload == {"target": "users", "ids": ["u1"]}
    assert users_op.key.endswith(".users")


def test_apply_quick_filter_roles_only(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("filters", id=QF_ID)
    )
    plan = sv_planners.plan_apply_quick_filter("patients", "Open", role_ids=["r1"])
    (op,) = plan.operations
    assert op.payload["target"] == "roles"


# ---------------------------------------------------------------------------
# Column templates — create/update/delete
# ---------------------------------------------------------------------------


PATIENT_NAME_ID = "c6a1233e-e31d-47c2-ab31-468e79be991c"
PATIENT_OWNER_ID = "35b02ad4-0d62-4cfb-90d4-dbe4b9dc5904"
PATIENT_DISPLAY_NAME_ID = "290227f1-fddc-45d4-92f9-90900ec4dbf9"
PATIENT_GENDER_ID = "7a55629f-6265-435e-b5a3-6c1be2d73164"


@pytest.fixture
def column_objects(monkeypatch):
    objs = {
        name: load_fixture(f"objects/{name}.json")
        for name in ("patients", "deals", "client_client")
    }
    # The deals fixture is trimmed to stage + value; every real object has name.
    objs["deals"]["fields"].append(
        {
            "id": "3daeb857-d8bd-4933-b7bd-44cf7754ebe2",
            "api_name": "name",
            "display_name": "Deal Name",
            "field_type": "text",
        }
    )
    monkeypatch.setattr(sv_planners, "get_object", lambda api_name: objs[api_name])


def _column(col_id: str, field_id: str, label: str, disabled: bool = False) -> dict:
    """One configuration_json column, as the UI POSTs it."""
    return {
        "id": col_id,
        "fieldId": field_id,
        "visible": True,
        "sortable": True,
        "width": "200px",
        "disabled": disabled,
        "label": label,
    }


def test_create_column_template_minimal_payload(no_existing_views, column_objects):
    """No columns given: just the name column, private like the UI's default."""
    plan = sv_planners.plan_create_column_template("patients", {"name": "Ops columns"})
    (op,) = plan.operations
    assert op.kind == "column_template" and op.action == "create"
    assert op.payload == {
        "name": "Ops columns",
        "configuration_json": {
            "columnOrder": ["name"],
            "columns": {
                "name": _column("name", PATIENT_NAME_ID, "Patient Name", disabled=True)
            },
        },
        "sharing_settings": UI_DEFAULT_SHARING,
    }
    assert "owner" not in op.payload


def test_create_column_template_builds_columns_like_the_ui(
    no_existing_views, column_objects
):
    """Built-in fields get a camelCase id, other fields their UUID, and the
    left-out name column goes first."""
    plan = sv_planners.plan_create_column_template(
        "patients",
        {"name": "Ops columns", "columns": ["owner", "display_name", "gender"]},
    )
    (op,) = plan.operations
    assert op.payload["configuration_json"] == {
        "columnOrder": ["name", "owner", "displayName", PATIENT_GENDER_ID],
        "columns": {
            "name": _column("name", PATIENT_NAME_ID, "Patient Name", disabled=True),
            "owner": _column("owner", PATIENT_OWNER_ID, "Owner"),
            "displayName": _column(
                "displayName", PATIENT_DISPLAY_NAME_ID, "Display Name"
            ),
            PATIENT_GENDER_ID: _column(PATIENT_GENDER_ID, PATIENT_GENDER_ID, "Gender"),
        },
    }
    assert op.preview["columns"] == ["Patient Name", "Owner", "Display Name", "Gender"]


def test_create_column_template_keeps_name_where_given(
    no_existing_views, column_objects
):
    plan = sv_planners.plan_create_column_template(
        "patients", {"name": "X", "columns": ["owner", "name"]}
    )
    (op,) = plan.operations
    assert op.payload["configuration_json"]["columnOrder"] == ["owner", "name"]


def test_create_column_template_pipeline_builtins(no_existing_views, column_objects):
    plan = sv_planners.plan_create_column_template(
        "deals", {"name": "X", "columns": ["stage", "deal_value"]}
    )
    (op,) = plan.operations
    assert op.payload["configuration_json"]["columnOrder"] == [
        "name",
        "stage",
        "44444444-4444-4444-8444-444444444444",
    ]


def test_create_column_template_contacts_full_name(no_existing_views, column_objects):
    """Contacts lead with fullName, which points at first_name."""
    plan = sv_planners.plan_create_column_template(
        "client_client",
        {"name": "X", "columns": ["email", "mobile_phone", "titles", "tags"]},
    )
    (op,) = plan.operations
    config = op.payload["configuration_json"]
    assert config["columnOrder"] == [
        "fullName",
        "email",
        "mobilePhone",
        "titles",
        "tags",
    ]
    first_name = next(
        f
        for f in load_fixture("objects/client_client.json")["fields"]
        if f["api_name"] == "first_name"
    )
    assert config["columns"]["fullName"] == _column(
        "fullName", first_name["id"], "Full Name", disabled=True
    )


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ({"columns": ["nope"]}, "no field 'nope' on 'patients'"),
        ({"columns": ["owner"], "configuration_json": {}}, "not both"),
    ],
)
def test_create_column_template_rejects_bad_columns(
    no_existing_views, column_objects, spec, match
):
    with pytest.raises(PlanError, match=match):
        sv_planners.plan_create_column_template("patients", {"name": "X", **spec})


def test_create_column_template_configuration_json_is_opaque_passthrough(
    no_existing_views,
):
    """A raw blob passes through byte-for-byte."""
    blob = {"columnOrder": ["name"], "columns": {"name": {"id": "name"}}}
    plan = sv_planners.plan_create_column_template(
        "patients", {"name": "X", "configuration_json": blob}
    )
    (op,) = plan.operations
    assert op.payload["configuration_json"] == blob


def test_create_column_template_collision_raises(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "list_saved_views",
        lambda *a, **k: [{"id": CT_ID, "name": "Ops columns"}],
    )
    with pytest.raises(PlanError, match="already exists"):
        sv_planners.plan_create_column_template("patients", {"name": "Ops columns"})


def _existing_columns() -> dict:
    """A column template as GET returns it after a UI PATCH: the slim
    {id, label, visible} entries."""
    return _existing(
        "configuration_json",
        id=CT_ID,
        configuration_json={
            "columnOrder": ["name", "owner"],
            "columns": {
                "name": {"id": "name", "label": "Patient Name", "visible": True},
                "owner": {"id": "owner", "label": "Owner", "visible": True},
            },
        },
    )


def test_update_column_template_replaces_columns(monkeypatch, column_objects):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing_columns()
    )
    plan = sv_planners.plan_update_column_template(
        "patients", "Big deals", {"columns": ["gender"]}
    )
    (op,) = plan.operations
    assert op.action == "update"
    assert op.payload["configuration_json"]["columnOrder"] == [
        "name",
        PATIENT_GENDER_ID,
    ]
    assert op.preview["diff"] == {
        "columns": "['Patient Name', 'Owner'] → ['Patient Name', 'Gender']"
    }


def test_update_column_template_diffs_raw_configuration_json(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing_columns()
    )
    blob = {"columnOrder": ["name"], "columns": {"name": {"id": "name"}}}
    plan = sv_planners.plan_update_column_template(
        "patients", "Big deals", {"configuration_json": blob}
    )
    (op,) = plan.operations
    assert op.payload == {"configuration_json": blob}


def test_update_column_template_no_changes_is_skip(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing_columns()
    )
    plan = sv_planners.plan_update_column_template(
        "patients", "Big deals", {"name": "Big deals"}
    )
    (op,) = plan.operations
    assert op.action == "skip"


def test_share_column_template_changes_only_what_is_passed(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing(
            "configuration_json",
            id=CT_ID,
            owner={"id": OWNER_ID, "display_name": "Owner"},
            sharing_settings=_live_sample_sharing(),
        ),
    )
    monkeypatch.setattr(sv_planners, "admin_role_id", lambda: ADMIN_ID)
    plan = sv_planners.plan_share_column_template(
        "patients", "Big deals", private=False, roles={SALES_ROLE_ID: "view"}
    )
    (op,) = plan.operations
    assert op.action == "update" and op.existing_uuid == CT_ID
    assert op.preview["diff"] == {
        "sharing.private": "True → False",
        "sharing.roles.view": f"[] → ['{SALES_ROLE_ID}']",
    }
    with pytest.raises(PlanError, match="Admin role already has admin on a column"):
        sv_planners.plan_share_column_template(
            "patients", "Big deals", roles={ADMIN_ID: "view"}
        )


def test_delete_column_template(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners, "find_saved_view", lambda *a, **k: _existing("configuration_json")
    )
    plan = sv_planners.plan_delete_column_template("patients", "Big deals")
    (op,) = plan.operations
    assert op.action == "delete" and op.kind == "column_template"


# ---------------------------------------------------------------------------
# Column templates — apply-to-roles / apply-to-users / apply-to-permission-groups
# ---------------------------------------------------------------------------


def test_apply_column_template_requires_a_target():
    with pytest.raises(PlanError, match="at least one"):
        sv_planners.plan_apply_column_template("patients", "Ops columns")


def test_apply_column_template_all_three_targets(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing("configuration_json", id=CT_ID),
    )
    plan = sv_planners.plan_apply_column_template(
        "patients",
        "Ops columns",
        role_ids=["r1"],
        user_ids=["u1"],
        permission_group_ids=["g1"],
    )
    roles_op, users_op, groups_op = plan.operations
    assert roles_op.payload == {"target": "roles", "ids": ["r1"]}
    assert users_op.payload == {"target": "users", "ids": ["u1"]}
    assert groups_op.payload == {"target": "permission_groups", "ids": ["g1"]}
    assert groups_op.key.endswith(".permission_groups")
    for op in plan.operations:
        assert op.existing_uuid == CT_ID


def test_apply_column_template_permission_groups_only(monkeypatch):
    monkeypatch.setattr(sv_planners, "resolve_object_id", lambda a: OBJ_ID)
    monkeypatch.setattr(
        sv_planners,
        "find_saved_view",
        lambda *a, **k: _existing("configuration_json", id=CT_ID),
    )
    plan = sv_planners.plan_apply_column_template(
        "patients", "Ops columns", permission_group_ids=["g1"]
    )
    (op,) = plan.operations
    assert op.payload["target"] == "permission_groups"


# ---------------------------------------------------------------------------
# Apply dispatch (respx) — plans.py routes each op kind to the right endpoint
# ---------------------------------------------------------------------------


@respx.mock
def test_apply_create_filter_group_posts_to_collection():
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{OBJ_ID}/filter-groups"
    ).mock(return_value=httpx.Response(201, json={"id": FG_ID}))
    op = PlanOperation(
        action="create",
        kind="filter_group",
        key="patients.Big deals",
        payload={"name": "Big deals", "config": {}, "hidden": False},
        parent_object_uuid=OBJ_ID,
    )
    result = plan_tools.apply_plan(
        Plan.build(env="testenv", summary="t", operations=[op])
    )
    assert route.call_count == 1
    assert result.all_ok
    assert result.results[0].server_uuid == FG_ID


@respx.mock
def test_apply_update_quick_filter_patches_item():
    route = respx.patch(
        f"{FAKE_BASE_URL}/api/custom-objects/{OBJ_ID}/quick-filters/{QF_ID}"
    ).mock(return_value=httpx.Response(200, json={"id": QF_ID}))
    op = PlanOperation(
        action="update",
        kind="quick_filter",
        key="patients.Open",
        payload={"name": "Open now"},
        existing_uuid=QF_ID,
        parent_object_uuid=OBJ_ID,
    )
    result = plan_tools.apply_plan(
        Plan.build(env="testenv", summary="t", operations=[op])
    )
    assert route.call_count == 1
    assert result.all_ok


@respx.mock
def test_apply_delete_column_template():
    route = respx.delete(
        f"{FAKE_BASE_URL}/api/custom-objects/{OBJ_ID}/columns/{CT_ID}"
    ).mock(return_value=httpx.Response(204))
    op = PlanOperation(
        action="delete",
        kind="column_template",
        key="patients.Ops columns",
        existing_uuid=CT_ID,
        parent_object_uuid=OBJ_ID,
    )
    result = plan_tools.apply_plan(
        Plan.build(env="testenv", summary="t", operations=[op])
    )
    assert route.call_count == 1
    assert result.all_ok


@respx.mock
def test_apply_quick_filter_to_roles():
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{OBJ_ID}/quick-filters/{QF_ID}/apply-to-roles"
    ).mock(return_value=httpx.Response(200, json={}))
    op = PlanOperation(
        action="apply",
        kind="quick_filter",
        key="patients.Open.roles",
        payload={"target": "roles", "ids": ["r1", "r2"]},
        existing_uuid=QF_ID,
        parent_object_uuid=OBJ_ID,
    )
    plan_tools.apply_plan(Plan.build(env="testenv", summary="t", operations=[op]))
    assert route.call_count == 1
    assert route.calls[0].request.content == b'{"role_ids":["r1","r2"]}'


@respx.mock
def test_apply_column_template_to_permission_groups():
    route = respx.post(
        f"{FAKE_BASE_URL}/api/custom-objects/{OBJ_ID}/columns/{CT_ID}"
        "/apply-to-permission-groups"
    ).mock(return_value=httpx.Response(200, json={}))
    op = PlanOperation(
        action="apply",
        kind="column_template",
        key="patients.Ops columns.permission_groups",
        payload={"target": "permission_groups", "ids": ["g1"]},
        existing_uuid=CT_ID,
        parent_object_uuid=OBJ_ID,
    )
    plan_tools.apply_plan(Plan.build(env="testenv", summary="t", operations=[op]))
    assert route.call_count == 1
    assert route.calls[0].request.content == b'{"permission_group_ids":["g1"]}'


@respx.mock
def test_apply_saved_view_missing_parent_object_uuid_fails_cleanly():
    """A malformed op (planning bug, not a live-API condition) is recorded as
    a failed OperationResult rather than raising — apply_plan's contract."""
    op = PlanOperation(
        action="create",
        kind="filter_group",
        key="patients.Bad",
        payload={"name": "Bad"},
        parent_object_uuid=None,
    )
    result = plan_tools.apply_plan(
        Plan.build(env="testenv", summary="t", operations=[op])
    )
    (r,) = result.results
    assert r.status == "failed"
    assert "no parent object id" in r.message


@respx.mock
def test_apply_saved_view_unknown_apply_target_fails_cleanly():
    op = PlanOperation(
        action="apply",
        kind="quick_filter",
        key="patients.Open.bogus",
        payload={"target": "bogus", "ids": ["x"]},
        existing_uuid=QF_ID,
        parent_object_uuid=OBJ_ID,
    )
    result = plan_tools.apply_plan(
        Plan.build(env="testenv", summary="t", operations=[op])
    )
    (r,) = result.results
    assert r.status == "failed"
    assert "unknown target" in r.message
