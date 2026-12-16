"""Filter-building DSL for Kizen's query format.

Build filters as Python expressions and serialize them to the wire shapes
accepted by records search, dashlets, and automation condition steps::

    with filter_context("patients"):
        expr = All(
            Field("first_name") == "Jack",
            Field("risk_level") in Options("High", "Critical"),
        )
        body = expr.as_dict()          # records-search body shape
        cfg = as_filter_config(expr)   # condition-step filter_config shape

Field/option/tag names are resolved to UUIDs against the env's schema via a
client that implements the small lookup surface of
:class:`kizen_builder.api.schema.SchemaClient`. Inside ``filter_context`` the
client rides thread-local state so operator overloading (``==``, ``in``)
works; pass ``client=`` explicitly in tests.

Kizen writes the workflow editor's layout (``view_model``) on each
automation rule saved without one. The CLI writes its own only for the rules
Kizen lays out wrong or not at all: a variable compared to a record
variable's field, a relative date on a variable or on a record variable's
field, and a record variable's field compared to another one's.

Ported from the internal ``kznclient`` library (kizen/filtering.py) — the
UI-parity tests in tests/test_*_parity.py are the captured spec for the
payload shapes this module emits.
"""

import contextlib
import json
import re
import threading
from datetime import UTC, date, datetime
from uuid import UUID

from kizen_builder.utils import match_option

_local_filter_cx = threading.local()
_default_client = None

DEFAULT_FIELDS = {"name", "email", "first_name", "last_name", "created", "stage"}


def get_default_client():
    """Return the process-wide schema client, creating one from the
    resolved profile's credentials on first use."""
    global _default_client
    if _default_client is None:
        from kizen_builder.api.schema import SchemaClient

        _default_client = SchemaClient.from_env()
    return _default_client


def set_default_client(client):
    """Install a schema client (or None to reset). Tests use this to inject
    an offline stub."""
    global _default_client
    _default_client = client


@contextlib.contextmanager
def filter_context(obj_id, client=None):
    """Resolve field names against ``obj_id`` for the conditions serialized
    inside the block. ``obj_id`` None sets no object, for a global
    automation's condition step: its rules test variables only."""
    prev_client = getattr(_local_filter_cx, "client", None)
    prev_obj_id = getattr(_local_filter_cx, "obj_id", None)
    if client is None:
        client = get_default_client()

    if obj_id is not None:
        try:
            UUID(obj_id)
            is_uuid = True
        except ValueError:
            is_uuid = False
        # Resolved outside the except block so a LookupError isn't chained to
        # the UUID parse failure.
        if not is_uuid:
            obj_id = client.custom_object(obj_id)["id"]

    _local_filter_cx.client = client
    _local_filter_cx.obj_id = obj_id
    try:
        yield
    finally:
        _local_filter_cx.client = prev_client
        _local_filter_cx.obj_id = prev_obj_id


def get_cx_client():
    if client := getattr(_local_filter_cx, "client", None):
        return client
    return get_default_client()


def get_cx_obj_id():
    return getattr(_local_filter_cx, "obj_id", None)


def _format_date_value(value):
    """
    Format date/datetime values the way the Kizen UI does:
    - datetime → ISO-8601 UTC with milliseconds, e.g. "2024-12-31T06:00:00.000Z"
    - date → "YYYY-MM-DD"
    - anything else passes through unchanged
    (datetime must be checked first; it is a subclass of date)
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC)
        return (
            value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"
        )
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return value


# Field types whose values are option uuids and whose =/!= take a BARE uuid
# (timezone options use the IANA name as both name and id, e.g. "America/Chicago")
_SINGLE_SELECT_TYPES = {"dropdown", "radio", "status", "yesnomaybe", "timezone"}

# Field types with has/!has/has_any/!has_any semantics and list values
_MULTI_OPTION_TYPES = {"checkboxes", "dynamictags"}

_HAS_CONDITION_MAP = {
    "contains": "has",
    "!contains": "!has",
    "=": "has",
    "!=": "!has",
    "is_any_of": "has_any",
    "is_none_of": "!has_any",
}

_LIST_VALUE_CONDITIONS = {"has", "!has", "has_any", "has_all", "has_none", "!has_any"}

# ---------------------------------------------------------------------------
# Which conditions each field type supports in the Kizen UI. Conditions are
# the DSL-level tokens produced by the Field methods (before the field-type-
# specific mapping in FilterCondition.as_dict). Anything outside these sets
# cannot be built in the UI and raises an informative error.
# (See docs/ui_filter_capture.md for the captured condition tables.)
# ---------------------------------------------------------------------------

_TEXT_CONDITIONS = {
    "=",
    "!=",
    "contains",
    "!contains",
    "starts_with",
    "ends_with",
    "!starts_with",
    "!ends_with",
    "is_blank",
}
_NUMBER_CONDITIONS = {"=", "!=", "<", "<=", ">", ">=", "between", "is_blank"}
# The editor's relative date ops, as (wire condition, direction). The value is
# {unit, anchor: "now", offset, direction} (confirmed live 2026-12-08).
_RELATIVE_DATE_OPS = {
    "within_past": ("between", "past"),
    "within_future": ("between", "future"),
    "not_within_past": ("!between", "past"),
    "not_within_future": ("!between", "future"),
}
_RELATIVE_DATE_UNITS = ("days", "hours")
_DATE_CONDITIONS = {
    "=",
    "!=",
    "<",
    "<=",
    ">",
    ">=",
    "between",
    "month_equals",
    "is_blank",
    *_RELATIVE_DATE_OPS,
}
_SINGLE_SELECT_CONDITIONS = {"=", "!=", "is_any_of", "is_none_of", "is_blank"}
_MULTI_OPTION_CONDITIONS = {
    "=",
    "!=",
    "contains",
    "!contains",
    "is_any_of",
    "is_none_of",
    "has_any",
    "is_blank",
}

_UI_SUPPORTED_CONDITIONS = {
    "text": _TEXT_CONDITIONS,
    "email": _TEXT_CONDITIONS,
    "longtext": {"is_blank"},
    "phonenumber": {"=", "contains", "is_blank"},
    "checkbox": {"="},
    "checkboxes": _MULTI_OPTION_CONDITIONS,
    "dynamictags": _MULTI_OPTION_CONDITIONS,
    "dropdown": _SINGLE_SELECT_CONDITIONS,
    "radio": _SINGLE_SELECT_CONDITIONS,
    "status": _SINGLE_SELECT_CONDITIONS,
    "yesnomaybe": _SINGLE_SELECT_CONDITIONS,
    "timezone": {"=", "!=", "is_blank"},
    "rating": {"=", "!=", "<", "<=", ">", ">=", "is_any_of", "is_none_of", "is_blank"},
    "integer": _NUMBER_CONDITIONS,
    "decimal": _NUMBER_CONDITIONS,
    "money": _NUMBER_CONDITIONS,
    "files": {">", ">=", "<", "is_blank"},
    "date": _DATE_CONDITIONS,
    "datetime": _DATE_CONDITIONS,
    "team_selector": {"=", "!=", "is_any_of", "is_none_of", "is_me", "is_blank"},
    "relationship": {"contains", "!contains", "is_any_of", "is_none_of", "is_blank"},
}

# Default fields whose UI condition list is more restrictive than their
# field type's (e.g. no Is Blank / Isn't Blank options).
_DEFAULT_FIELD_CONDITION_OVERRIDES = {
    "created": _DATE_CONDITIONS - {"is_blank"},
    "updated": _DATE_CONDITIONS - {"is_blank"},
    "owner": {"=", "!=", "is_any_of", "is_none_of", "is_me"},
    "email_status": _SINGLE_SELECT_CONDITIONS - {"is_blank"},
}

_STAGE_CONDITIONS = {
    "=",
    "!=",
    "is_any_of",
    "is_none_of",
    "time_in_stage",
    "entered_stage",
    "left_stage",
}


# Comparing a field to an automation variable (condition, search_records and
# find_single_record steps). The field types the Kizen UI offers "Variable" on, and the variable
# kinds (data_type, is_array) its picker lists for each, as captured from the
# UI 2026-10-14 (email: 2026-10-30). An entity array must hold the
# relationship's related object.
_VARIABLE_KINDS = {
    "dropdown": {("string", True), ("uuid", True)},
    "checkboxes": {("string", True), ("uuid", True)},
    "team_selector": {("string", True), ("uuid", True), ("employee", False)},
    "relationship": {("string", True), ("uuid", True), ("entity", True)},
    "text": {("string", False)},
    "email": {("string", False)},
}
# The field types compared to one string variable, with _STRING_VARIABLE_OPS.
# The others take an array, with _ARRAY_VARIABLE_OPS.
_STRING_VARIABLE_FIELDS = {"text", "email"}


# A variable ("variable_value") tested against a value, or a field or a
# variable compared to a record variable's field ("record_variable_field"):
# spec op -> (wire condition, the editor's token), by the kind of value
# compared. Tokens are Kizen's own layout writer's (confirmed live 2026-12-08).
_SHARED_COMPARISONS = {"=": ("=", "equals"), "!=": ("!=", "does_not_equal")}
_COMPARISONS = {
    "string": {
        **_SHARED_COMPARISONS,
        "contains": ("contains", "contains"),
        "not_contains": ("!contains", "does_not_contain"),
        "starts_with": ("starts_with", "starts_with"),
        "ends_with": ("ends_with", "ends_with"),
    },
    "number": {
        **_SHARED_COMPARISONS,
        "<": ("<", "less_than"),
        "<=": ("<=", "less_than_or_equal_to"),
        ">": (">", "more_than"),
        ">=": (">=", "more_than_or_equal_to"),
    },
    "date": {
        **_SHARED_COMPARISONS,
        "<": ("<", "earlier_than"),
        "<=": ("<=", "earlier_than_or_on"),
        ">": (">", "later_than"),
        ">=": (">=", "later_than_or_on"),
    },
}
_FIELD_COMPARISON_KINDS = {
    "text": "string",
    "email": "string",
    "integer": "number",
    "decimal": "number",
    "money": "number",
    "date": "date",
    "datetime": "date",
}
_VARIABLE_COMPARISON_KINDS = {
    "string": "string",
    "number": "number",
    "date": "date",
    "datetime": "date",
}
# A variable of any kind tested for a value. Both send condition "is_blank"
# with value true or false (confirmed live 2026-12-16).
_VARIABLE_BLANK_OPS = ("is_blank", "not_blank")


class VariableReferenceError(ValueError):
    """A filter spec's variable or record variable field doesn't fit its
    field or the declarations. The automation planner prefixes the step's
    key."""


def _comparison(kinds, type_, op, subject, target):
    """The (wire condition, token) for ``op`` on a ``type_`` subject, or
    the refusal naming what works."""
    ops = _COMPARISONS.get(kinds.get(type_))
    if ops is None:
        raise VariableReferenceError(
            f"{subject} ({type_}) can't be compared to {target}. Types that "
            f"can: {', '.join(sorted(kinds))}"
        )
    if op not in ops:
        raise VariableReferenceError(
            f"op '{op}' can't compare {subject} ({type_}) to {target}. Use one "
            f"of: {', '.join(ops)}"
        )
    return ops[op]


def _record_variable_field(client, rvf):
    """The object and field a record variable field names."""
    obj = client.custom_object(rvf["data_subtype"])
    field = client.get_field(obj["id"], rvf["field"])
    if field is None:
        raise VariableReferenceError(f"{obj['name']} has no field '{rvf['field']}'")
    return obj, field


def _field_head(field, ref):
    """A field rule's ``type``, ``subtype`` and ``field``."""
    if field["is_default"]:
        return {"type": "fields", "subtype": "non_custom", "field": ref}
    return {
        "type": "fields_v2",
        "subtype": "custom",
        "field": f'"custom"::{field["id"]}',
    }


def _check_ui_supported(field, condition):
    field_type = field["field_type"]
    if field["is_default"] and field["name"] == "stage":
        allowed = _STAGE_CONDITIONS
    elif field["is_default"] and field["name"] in _DEFAULT_FIELD_CONDITION_OVERRIDES:
        allowed = _DEFAULT_FIELD_CONDITION_OVERRIDES[field["name"]]
    else:
        allowed = _UI_SUPPORTED_CONDITIONS.get(field_type)
    if allowed is not None and condition not in allowed:
        raise ValueError(
            f"The Kizen UI does not support condition {condition!r} on field "
            f"{field['name']!r} (field type {field_type!r}). "
            f"Supported conditions: {', '.join(sorted(allowed))}. "
            f"(is_blank covers both is_blank() and not_blank())"
        )


def _relative_value(op, days, hours):
    """A relative date op's wire value, from exactly one of days or hours."""
    given = {"days": days, "hours": hours}
    given = {unit: n for unit, n in given.items() if n is not None}
    if len(given) != 1:
        raise ValueError(
            f'op "{op}" takes exactly one of: {", ".join(_RELATIVE_DATE_UNITS)}'
        )
    ((unit, amount),) = given.items()
    if not isinstance(amount, int) or isinstance(amount, bool) or amount < 1:
        raise ValueError(
            f'op "{op}": {unit} must be a whole number of 1 or more, '
            f"got {json.dumps(amount, default=repr)}"
        )
    return {
        "unit": unit,
        "anchor": "now",
        "offset": str(amount),
        "direction": _RELATIVE_DATE_OPS[op][1],
    }


class FilterCondition:
    def __init__(
        self,
        field,
        condition,
        value,
        extra=None,
        variable=None,
        record_variable_field=None,
        record_variable=None,
    ):
        self.field = field
        self.condition = condition
        self.value = value
        self.extra = extra
        # {name, data_type, is_array[, data_subtype]}: compare to this
        # automation variable instead of `value`.
        self.variable = variable
        # {name, field, data_subtype, ...}: compare to this record
        # variable's field instead; `condition` is then the spec op.
        self.record_variable_field = record_variable_field
        # {name, data_subtype, ...}: `field` is on this record variable's
        # record, not the filtered one.
        self.record_variable = record_variable

    def as_dict(self, parent=None):
        client = get_cx_client()
        obj_id = get_cx_obj_id()
        rv = self.record_variable
        no_stage = "the stage field can't be tested on a record variable"
        if rv is not None:
            if self.condition in _STAGE_OP_COMPARISONS:
                raise VariableReferenceError(no_stage)
            rv_obj = client.custom_object(rv["data_subtype"])
            obj_id = rv_obj["id"]
        elif obj_id is None:
            raise ValueError(f"field '{self.field}' has no object to resolve against")
        field = client.get_field(obj_id, self.field)

        if field is None:
            if rv is not None:
                raise VariableReferenceError(
                    f"{rv_obj['name']} has no field '{self.field}'"
                )
            raise ValueError(
                f"Unknown field {self.field!r} on object {obj_id!r}. "
                f"Use the field's api name (or its uuid)."
            )
        if rv is not None and field["is_default"] and field["name"] == "stage":
            raise VariableReferenceError(no_stage)

        tail = None
        if self.variable is not None:
            clause = self._variable_clause(field, client, obj_id)
        elif self.record_variable_field is not None:
            clause, tail = self._record_variable_field_clause(field, client)
        else:
            clause = self._value_clause(field, client, obj_id)
            if rv is not None and self.condition in _RELATIVE_DATE_OPS:
                tail = _relative_tail(self.condition, clause["value"])
        if rv is None:
            return clause
        rule = {
            "type": "variable",
            "subtype": "entity_variable_field",
            "entity_variable_name": rv["name"],
            # The api_name, as the editor saves it; a default field's UUID
            # is refused (confirmed live 2026-12-08).
            "field": field["name"],
            **{
                k: v for k, v in clause.items() if k not in ("type", "subtype", "field")
            },
        }
        # Kizen lays out the other rules itself; its layout equals the
        # editor's for a static value and a variable. It lays out a relative
        # date and another record variable's field wrong (2026-12-08).
        if tail is not None:
            rule["view_model"] = [
                _filter_type_entry(client, "entity_variable_field"),
                ["entity_variable", _entity_variable(rv["name"], rv_obj)],
                ["field_id", _field_ref(rv_obj, field)],
                *tail,
            ]
        return rule

    def _value_clause(self, field, client, obj_id):
        """The clause for "<field> <op> <value>"."""
        _check_ui_supported(field, self.condition)

        field_type = field["field_type"]
        condition = self.condition
        value = self.value
        extra = dict(self.extra or {})

        if isinstance(value, tuple):
            value = list(value)

        # Translate an option name to its uuid; values that aren't options
        # pass through unchanged.
        def opt_id(v):
            match = match_option(field.get("options"), v)
            return match["id"] if match else v

        def tag_id(v):
            """
            dynamictags options live in a separate endpoint (field metadata has
            no "options"); translate tag names to ids via the API. Values that
            are already uuids pass through unchanged.
            """
            if not isinstance(v, str):
                return v
            try:
                UUID(v)
                return v
            except ValueError:
                pass
            for tag in client.get_field_tags(obj_id, field["id"], v):
                if tag["name"].lower() == v.lower():
                    return tag["id"]
            return v

        # "Is Me" is expressed by the API as `= "is_me"`
        if condition == "is_me":
            condition = "="
            value = "is_me"

        # --- stage is a default field with a special payload shape ---------
        # Unlike other options, an unknown stage is refused here: the server
        # answers a stage name or a foreign uuid with a 400 or a 500.
        if field["is_default"] and field["name"] == "stage":
            stages = field.get("options") or []

            def stage_id(v):
                match = match_option(stages, v)
                if match is None:
                    obj_name = client.custom_object(obj_id).get("name") or obj_id
                    raise ValueError(
                        f"stage '{v}' isn't a stage of '{obj_name}'. Stages: "
                        + ", ".join(opt["name"] for opt in stages)
                    )
                return match["id"]

            if isinstance(value, list):
                value = [stage_id(v) for v in value]
            else:
                value = stage_id(value)
            return {
                "type": "fields_v2",
                "subtype": "non_custom",
                "field": "stage",
                "overwrite": {"type": "stage"},
                "condition": condition,
                "value": value,
                **extra,
            }

        # --- field-type-specific condition/value handling -------------------
        if field_type in _MULTI_OPTION_TYPES:
            if condition == "=" and value == []:
                condition, value = "is_blank", True
            elif condition == "!=" and value == []:
                condition, value = "is_blank", False
            elif condition in _HAS_CONDITION_MAP:
                condition = _HAS_CONDITION_MAP[condition]
            if condition in _LIST_VALUE_CONDITIONS:
                if not isinstance(value, list):
                    value = [value]
                translate = tag_id if field_type == "dynamictags" else opt_id
                value = [translate(v) for v in value]

        elif field_type in _SINGLE_SELECT_TYPES:
            # =/!= take a bare option uuid; any-of conditions take a list.
            # Contacts' default email_status field is special: the API takes
            # snake_case slugs of the option names ("Opted In" -> "opted_in"),
            # not option uuids.
            if field["is_default"] and self.field == "email_status":

                def translate(v):
                    return v.lower().replace(" ", "_") if isinstance(v, str) else v
            else:
                translate = opt_id
            if isinstance(value, list):
                value = [translate(v) for v in value]
            elif condition in {"=", "!="}:
                value = translate(value)

        elif field_type == "rating":
            # rating values are the numbers as strings, NOT option uuids.
            # Kizen saves a number that isn't an option, and the editor then
            # shows the rule with no value.
            if condition != "is_blank":
                value = (
                    [str(v) for v in value] if isinstance(value, list) else str(value)
                )
                codes = [o["code"] for o in field.get("options") or []]
                values = value if isinstance(value, list) else [value]
                unknown = [v for v in values if v not in codes]
                if unknown:
                    raise ValueError(
                        f"rating field {field['name']!r} has no option "
                        f"{unknown[0]!r}. Valid options: {', '.join(codes)}"
                    )

        elif field_type == "relationship":
            # contains/!contains keep their tokens but take a list of record uuids
            if condition in {"contains", "!contains"} and not isinstance(value, list):
                value = [value]

        elif field_type in {"date", "datetime"}:
            if condition in _RELATIVE_DATE_OPS:
                if field_type == "date" and value["unit"] == "hours":
                    raise ValueError(
                        f"op \"{condition}\" on field '{field['name']}' (date) "
                        "takes days; hours needs a date-time field"
                    )
                condition = _RELATIVE_DATE_OPS[condition][0]
                value = dict(value)
            elif isinstance(value, list):
                value = [_format_date_value(v) for v in value]
            else:
                value = _format_date_value(value)

        elif field_type == "checkbox":
            if condition == "=":
                value = value in {"yes", True, "checked"}

        return {
            **_field_head(field, self.field),
            "condition": condition,
            "value": value,
            **extra,
        }

    def _variable_clause(self, field, client, obj_id):
        """The clause the UI writes for "<field> <op> Variable '<name>'",
        less the ``view_model`` Kizen writes when the rule is saved."""
        field_type = field["field_type"]
        var = self.variable
        name, data_type = var["name"], var["data_type"]
        is_array = bool(var.get("is_array"))
        kinds = _VARIABLE_KINDS.get(field_type)
        if kinds is None or (field["is_default"] and field["name"] == "stage"):
            raise VariableReferenceError(
                f"field '{self.field}' ({field_type}) can't be compared to a "
                f"variable. Field types that can: {', '.join(sorted(_VARIABLE_KINDS))}"
            )
        takes_string = field_type in _STRING_VARIABLE_FIELDS
        ops = _STRING_VARIABLE_OPS if takes_string else _ARRAY_VARIABLE_OPS
        if self.condition not in ops.values():
            op = next(k for k, v in _VARIABLE_OPS.items() if v == self.condition)
            raise VariableReferenceError(
                f"op '{op}' can't compare field '{self.field}' ({field_type}) to a "
                f"variable. Use one of: {', '.join(ops)}"
            )
        if takes_string and (data_type, is_array) != ("string", False):
            kind = f"{data_type} array" if is_array else data_type
            raise VariableReferenceError(
                f"field '{self.field}' ({field_type}) can't be compared to a "
                f"{kind} variable; it takes a single string variable"
            )
        relation = field.get("relation") or {}
        subtype = None
        if data_type == "entity" and var.get("data_subtype"):
            subtype = client.custom_object(var["data_subtype"])
        if (data_type, is_array) not in kinds or (
            data_type == "entity"
            and (subtype is None or subtype["id"] != relation.get("related_object"))
        ):
            if not is_array:
                raise VariableReferenceError(
                    f"variable '{name}' isn't an array — comparing a field to a "
                    "variable needs an array variable"
                )
            kind = f"entity ({subtype['name']})" if subtype else data_type
            article = "an" if data_type == "entity" else "a"
            raise VariableReferenceError(
                f"field '{self.field}' ({field_type}) can't be compared to "
                f"{article} {kind} array variable"
            )

        condition = self.condition
        if field_type in _MULTI_OPTION_TYPES:
            condition = _HAS_CONDITION_MAP.get(condition, condition)
        return {
            **_field_head(field, self.field),
            "condition": condition,
            "value": name,
            "value_type": "variable",
        }

    def _record_variable_field_clause(self, field, client):
        """The clause for "<field> <op> Record Variable Field", and the tail
        of the editor's layout for it on a record variable's field (UI
        save, 2026-12-08). Kizen lays out a field rule's itself."""
        rvf = self.record_variable_field
        condition, token = _comparison(
            _FIELD_COMPARISON_KINDS,
            field["field_type"],
            self.condition,
            f"field '{self.field}'",
            "a record variable field",
        )
        rvf_obj, rvf_field = _record_variable_field(client, rvf)
        clause = {
            **_field_head(field, self.field),
            "condition": condition,
            "value": rvf["name"],
            "value_type": "entity_variable_field",
            "entity_variable_field": rvf_field["id"],
        }
        tail = [
            ["condition", token],
            ["value_type", "entity_variable_field"],
            ["rhs_entity_variable", _entity_variable(rvf["name"], rvf_obj)],
            ["rhs_entity_variable_field", _field_ref(rvf_obj, rvf_field)],
        ]
        return clause, tail


class VariableValue:
    """A test of an automation variable ("Variable Value" in the editor)
    against a static value, a record variable's field or a relative date."""

    def __init__(self, variable, op, value=None, record_variable_field=None):
        # {name, data_type, is_array[, data_subtype]}
        self.variable = variable
        self.op = op
        # A relative op's value is {unit, anchor, offset, direction}.
        self.value = value
        self.record_variable_field = record_variable_field

    def as_dict(self, parent=None):
        var = self.variable
        rvf = self.record_variable_field
        name = var["name"]
        type_ = var["data_type"] + (" array" if var.get("is_array") else "")
        head = {
            "type": "variable",
            "subtype": "automation_variable",
            "lhs_variable_name": name,
        }
        # Kizen writes the editor's layout for the blank and boolean rules
        # (confirmed live 2026-12-16), so they carry none.
        if self.op in _VARIABLE_BLANK_OPS:
            # true is blank, false has a value. The editor writes
            # "is_not_blank" only as the layout's token.
            return {**head, "condition": "is_blank", "value": self.op == "is_blank"}
        if type_ == "boolean":
            return {**head, **self._boolean_clause()}
        if isinstance(self.value, bool):
            raise VariableReferenceError(
                f"variable '{name}' ({type_}) takes a string or number \"value\"; "
                "true and false are only for a boolean variable"
            )
        if self.op in _RELATIVE_DATE_OPS:
            return self._relative_clause(type_)
        condition, token = _comparison(
            _VARIABLE_COMPARISON_KINDS,
            type_,
            self.op,
            f"variable '{name}'",
            "a record variable field" if rvf else "a value",
        )
        clause = {**head, "condition": condition}
        if rvf is None:
            return {**clause, "rhs_value": str(self.value), "rhs_value_type": "static"}
        client = get_cx_client()
        rvf_obj, rvf_field = _record_variable_field(client, rvf)
        return {
            **clause,
            "rhs_value": rvf["name"],
            "rhs_value_type": "entity_variable_field",
            "value_type": "entity_variable_field",
            "entity_variable_field": rvf_field["id"],
            # Kizen writes no layout for this rule, so the CLI writes the
            # one the editor saves.
            "view_model": [
                *_variable_layout_head(client, var),
                ["condition", token],
                ["value_type", "entity_variable_field"],
                ["entity_variable", _entity_variable(rvf["name"], rvf_obj)],
                ["entity_variable_field", _field_ref(rvf_obj, rvf_field)],
            ],
        }

    def _boolean_clause(self):
        """The editor's only boolean test: ``=`` a JSON true or false. Kizen
        writes no layout for ``!=`` or a string value (2026-12-16)."""
        name = self.variable["name"]
        if self.op != "=":
            raise VariableReferenceError(
                f"op '{self.op}' can't test boolean variable '{name}'. Use one "
                f"of: =, {', '.join(_VARIABLE_BLANK_OPS)}"
            )
        if not isinstance(self.value, bool):
            raise VariableReferenceError(
                f'variable \'{name}\' is a boolean; test it with "op": "=" and '
                '"value": true or false'
            )
        return {"condition": "=", "rhs_value": self.value, "rhs_value_type": "static"}

    def _relative_clause(self, type_):
        name, op, value = self.variable["name"], self.op, self.value
        if type_ not in ("date", "datetime"):
            raise VariableReferenceError(
                f"op \"{op}\" needs a date or date-time variable; '{name}' is {type_}"
            )
        if type_ == "date" and value["unit"] == "hours":
            raise VariableReferenceError(
                f"op \"{op}\" on variable '{name}' (date) takes days; hours needs "
                "a date-time variable"
            )
        return {
            "type": "variable",
            "subtype": "automation_variable",
            "lhs_variable_name": name,
            "condition": _RELATIVE_DATE_OPS[op][0],
            "rhs_value": value,
            "rhs_value_type": "static",
            # Kizen's layout for it is wrong, or missing on !between
            # (2026-12-08), so the CLI writes the one the editor saves.
            "view_model": [
                *_variable_layout_head(get_cx_client(), self.variable),
                *_relative_tail(op, value),
            ],
        }


# The editor's layout (view_model) entries, as the UI saved them 2026-12-08.


def _filter_type_entry(client, filter_type):
    """The ``filter_type`` entry every layout opens with. Its vars name the
    filtered object, even when the rule tests a record variable's field.
    In a search step that's taken to be the searched object, unconfirmed
    where it differs from the automation's. With no object (a global
    automation's condition step) they name none, as the editor and Kizen
    save it (confirmed live 2026-12-16)."""
    obj_id = get_cx_obj_id()
    object_vars = []
    if obj_id is not None:
        obj = client.custom_object(obj_id)
        object_type = (
            "client_client"
            if obj.get("fetch_url") == "client"
            else obj.get("object_type")
        )
        object_vars = [["custom_object_id", obj_id], ["object_type", object_type]]
    tags = client.get_field("client_client", "tags")
    return [
        "filter_type",
        {
            "vars": [
                ["fields_settings_search", True],
                *object_vars,
                ["client_tag_field_id", tags["id"] if tags else None],
            ],
            "filter_type": filter_type,
        },
    ]


def _variable_layout_head(client, var):
    """A "Variable Value" rule's layout up to its condition."""
    return [
        _filter_type_entry(client, "variable"),
        [
            "lhs_variable",
            {
                "name": var["name"],
                "is_array": bool(var.get("is_array")),
                "data_type": var["data_type"],
            },
        ],
    ]


def _entity_variable(name, obj):
    """A single record variable on ``obj``, as a layout names it."""
    return {
        "name": name,
        "is_array": False,
        "data_type": "entity",
        "data_subtype": {
            "id": obj["id"],
            "name": obj["name"],
            "deleted": False,
            "description": obj.get("description"),
            "entity_name": obj.get("entity_name"),
            "object_name": obj.get("object_name"),
            "object_type": obj.get("object_type"),
        },
    }


def _field_ref(obj, field):
    """A record variable's field, as a layout looks it up."""
    relation = field.get("relation") or {}
    return {
        # /custom-objects/ even on a pipeline, unlike a field rule's.
        "url": f"/custom-objects/{obj['id']}/fields/{field['id']}",
        "method": "GET",
        "error_message": {"404": "The field has been deleted"},
        "error_response": {
            "name": field["name"],
            # Captured only for fields with no relation ({}); a relationship
            # field's keys are a guess.
            "relation": {
                k: relation[k] for k in ("fetch_url", "related_object") if k in relation
            },
            "field_type": field["field_type"],
        },
    }


def _relative_tail(op, value):
    """A relative date rule's layout from its condition on."""
    return [
        ["condition", op],
        ["value_type", "static"],
        ["interval_value", value["offset"]],
        ["interval", value["unit"]],
    ]


class All:
    _group_and = True

    def __init__(self, *children):
        # Process children and convert boolean results back to FilterConditions
        processed_children = []

        num_contains_children = sum(1 for c in children if isinstance(c, bool))
        result_stack_start_index = 0
        if hasattr(_local_filter_cx, "in_result_stack"):
            result_stack_start_index = (
                len(_local_filter_cx.in_result_stack) - num_contains_children
            )

        for child in children:
            if (
                isinstance(child, bool)
                and hasattr(_local_filter_cx, "in_result_stack")
                and _local_filter_cx.in_result_stack
            ):
                condition = _local_filter_cx.in_result_stack.pop(
                    result_stack_start_index
                )
                # Check if this was a 'not in' operation (child is False)
                if child is False and condition.condition == "is_any_of":
                    condition.condition = "is_none_of"
                processed_children.append(condition)
            else:
                processed_children.append(child)
        self.children = processed_children

    def as_dict(self, parent=None):
        any_children_are_groups = any(
            isinstance(child, (Any, All)) for child in self.children
        )

        if any_children_are_groups:
            # Separate group children from filter children
            filters = [c for c in self.children if not isinstance(c, (Any, All))]
            groups = [c for c in self.children if isinstance(c, (Any, All))]

            # Create the result
            children = []
            if filters:
                # Combine all non-group filters into one group
                children.append(self.__class__(*filters))
            children.extend(groups)
        else:
            children = self.children

        children_key = "query" if any_children_are_groups else "filters"
        result = {
            "and": self._group_and,
            children_key: [child.as_dict(parent=self) for child in children],
        }

        # kizen expects the outermost JSON object to contain "query"
        if not parent and "filters" in result:
            result = {"and": self._group_and, "query": [result]}

        return result


class Any(All):
    _group_and = False


class Field:
    """
    This class should be as simple as possible. We want to capture all logic and transformation
    in FilterCondition (and in particular, most in FilterCondition.as_dict(), which is called
    after the filter is fully constructed).
    """

    def __init__(self, field):
        self.field_apiname = field

    def __eq__(self, other):
        return self.equals(other)

    def __ne__(self, other):
        return self.not_equals(other)

    def __lt__(self, other):
        return FilterCondition(self.field_apiname, "<", other)

    def __le__(self, other):
        return FilterCondition(self.field_apiname, "<=", other)

    def __gt__(self, other):
        return FilterCondition(self.field_apiname, ">", other)

    def __ge__(self, other):
        return FilterCondition(self.field_apiname, ">=", other)

    def __contains__(self, item):
        condition = self.contains(item)
        # Store in thread-local storage using a stack to handle multiple operations
        if not hasattr(_local_filter_cx, "in_result_stack"):
            _local_filter_cx.in_result_stack = []
        _local_filter_cx.in_result_stack.append(condition)
        return True

    def is_checked(self):
        return self.equals(True)

    def not_checked(self):
        return self.equals(False)

    def equals(self, val):
        return FilterCondition(self.field_apiname, "=", val)

    def not_equals(self, val):
        return FilterCondition(self.field_apiname, "!=", val)

    def contains(self, val):
        return FilterCondition(self.field_apiname, "contains", val)

    def not_contains(self, val):
        return FilterCondition(self.field_apiname, "!contains", val)

    def startswith(self, val):
        return FilterCondition(self.field_apiname, "starts_with", val)

    def endswith(self, val):
        return FilterCondition(self.field_apiname, "ends_with", val)

    def not_startswith(self, val):
        return FilterCondition(self.field_apiname, "!starts_with", val)

    def not_endswith(self, val):
        return FilterCondition(self.field_apiname, "!ends_with", val)

    def not_blank(self):
        return FilterCondition(self.field_apiname, "is_blank", False)

    def is_blank(self):
        return FilterCondition(self.field_apiname, "is_blank", True)

    def month_equals(self, month):
        """month is 1-12 (January=1)"""
        return FilterCondition(self.field_apiname, "month_equals", month)

    def earlier_than(self, val):
        return FilterCondition(self.field_apiname, "<", val)

    def earlier_than_or_on(self, val):
        return FilterCondition(self.field_apiname, "<=", val)

    def later_than(self, val):
        return FilterCondition(self.field_apiname, ">", val)

    def later_than_or_on(self, val):
        return FilterCondition(self.field_apiname, ">=", val)

    def between(self, start, end):
        return FilterCondition(self.field_apiname, "between", [start, end])

    def within_past(self, days=None, hours=None):
        return self._relative_date("within_past", days, hours)

    def within_future(self, days=None, hours=None):
        return self._relative_date("within_future", days, hours)

    def not_within_past(self, days=None, hours=None):
        return self._relative_date("not_within_past", days, hours)

    def not_within_future(self, days=None, hours=None):
        return self._relative_date("not_within_future", days, hours)

    def _relative_date(self, op, days, hours):
        return FilterCondition(self.field_apiname, op, _relative_value(op, days, hours))

    def is_any_of(self, *values):
        return FilterCondition(self.field_apiname, "is_any_of", values)

    def not_any_of(self, *values):
        return FilterCondition(self.field_apiname, "is_none_of", values)

    def is_me(self):
        return FilterCondition(self.field_apiname, "is_me", None)

    def has_any(self, *values):
        return FilterCondition(self.field_apiname, "has_any", values)

    def has_all(self, *values):
        return FilterCondition(self.field_apiname, "has_all", values)

    def has_none(self, *values):
        return FilterCondition(self.field_apiname, "has_none", values)

    # --- stage-specific conditions ------------------------------------------

    _STAGE_COMPARISONS = {
        "on": "=",
        "not_on": "!=",
        "earlier_than": "<",
        "earlier_than_or_on": "<=",
        "later_than": ">",
        "later_than_or_on": ">=",
    }

    def time_in_stage(self, stage, more_than=None, less_than=None, units="days"):
        if (more_than is None) == (less_than is None):
            raise ValueError("pass exactly one of more_than= or less_than=")
        if more_than is not None:
            comparison_condition, amount = ">", more_than
        else:
            comparison_condition, amount = "<", less_than
        return FilterCondition(
            self.field_apiname,
            "time_in_stage",
            stage,
            extra={
                "comparison_condition": comparison_condition,
                "comparison_value": str(amount),
                "comparison_type": units,
            },
        )

    def _stage_date_condition(self, condition, stage, kwargs):
        if len(kwargs) != 1 or next(iter(kwargs)) not in self._STAGE_COMPARISONS:
            raise ValueError(
                f"pass exactly one of: {', '.join(self._STAGE_COMPARISONS)}=<date>"
            )
        kw, val = next(iter(kwargs.items()))
        if isinstance(val, datetime):
            val = val.date()
        if isinstance(val, date):
            val = val.strftime("%Y-%m-%d")
        return FilterCondition(
            self.field_apiname,
            condition,
            stage,
            extra={
                "comparison_condition": self._STAGE_COMPARISONS[kw],
                "comparison_value": val,
            },
        )

    def entered_stage(self, stage, **kwargs):
        return self._stage_date_condition("entered_stage", stage, kwargs)

    def left_stage(self, stage, **kwargs):
        return self._stage_date_condition("left_stage", stage, kwargs)


# ---------------------------------------------------------------------------
# Contact-specific (non-field) filters
#
# The Contacts list UI offers filter categories beyond "Fields" that POST
# entirely different filter shapes. See docs/ui_filter_capture.md.
# ---------------------------------------------------------------------------


def _is_uuid(value):
    try:
        UUID(value)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


class _TagsFilter:
    def __init__(self, condition, tags=()):
        self.condition = condition
        self.tags = tags

    def as_dict(self, parent=None):
        d = {"type": "tags", "subtype": "tag", "condition": self.condition}
        if self.condition not in {"is_blank", "is_not_blank"}:
            client = get_cx_client()
            d["ids"] = [self._tag_id(client, t) for t in self.tags]
        return d

    @staticmethod
    def _tag_id(client, value):
        if _is_uuid(value):
            return value
        for tag in client.get_contact_tags(value):
            if tag["name"].lower() == value.lower():
                return tag["id"]
        return value


class Tags:
    """Contact "Tags" filter category (contacts only)."""

    @staticmethod
    def has(tag):
        return _TagsFilter("has", (tag,))

    @staticmethod
    def has_not(tag):
        return _TagsFilter("has_not", (tag,))

    @staticmethod
    def any_of(*tags):
        return _TagsFilter("has_any", tags)

    @staticmethod
    def none_of(*tags):
        return _TagsFilter("has_none", tags)

    @staticmethod
    def is_blank():
        return _TagsFilter("is_blank")

    @staticmethod
    def not_blank():
        return _TagsFilter("is_not_blank")


class _SubscriptionListFilter:
    def __init__(self, status, lists):
        self.status = status
        self.lists = lists

    def as_dict(self, parent=None):
        client = get_cx_client()
        return {
            "type": "subscription_lists",
            "subtype": "subscription_list",
            "status": self.status,
            "subscription_list_ids": [
                self._list_id(client, item) for item in self.lists
            ],
        }

    @staticmethod
    def _list_id(client, value):
        if _is_uuid(value):
            return value
        for sub_list in client.get_subscription_lists():
            if sub_list["name"].lower() == value.lower():
                return sub_list["id"]
        return value


class SubscriptionLists:
    """Contact "Subscription Lists" filter category (contacts only)."""

    @staticmethod
    def is_opted_in(subscription_list):
        return _SubscriptionListFilter("is_opted_in", (subscription_list,))

    @staticmethod
    def is_not_opted_in(subscription_list):
        return _SubscriptionListFilter("is_not_opted_in", (subscription_list,))

    @staticmethod
    def is_opted_out_of(subscription_list):
        return _SubscriptionListFilter("is_opted_out_of", (subscription_list,))

    @staticmethod
    def opted_in_to_any_of(*subscription_lists):
        return _SubscriptionListFilter("opted_in_to_any_of", subscription_lists)

    @staticmethod
    def opted_in_to_none_of(*subscription_lists):
        return _SubscriptionListFilter("opted_in_to_none_of", subscription_lists)


class _MessageFilter:
    def __init__(self, operator, event, last_n_days=None):
        self.operator = operator
        self.event = event
        self.last_n_days = last_n_days

    def as_dict(self, parent=None):
        return {
            "type": "library_messages",
            "subtype": "sent_messages",
            "operator": self.operator,
            "event": self.event,
            "last_n_days": str(self.last_n_days)
            if self.last_n_days is not None
            else None,
        }


def _message_method(operator, event):
    @staticmethod
    def method(last_n_days=None):
        return _MessageFilter(operator, event, last_n_days)

    return method


class Messages:
    """Contact "Messages" filter category (contacts only)."""

    sent = _message_method("has_matches", "sent")
    not_sent = _message_method("has_no_matches", "sent")
    delivered = _message_method("has_matches", "delivered")
    not_delivered = _message_method("has_no_matches", "delivered")
    opened = _message_method("has_matches", "opened")
    didnt_open = _message_method("has_no_matches", "opened")
    clicked_link = _message_method("has_matches", "clicked")
    didnt_click_link = _message_method("has_no_matches", "clicked")
    opened_attachment = _message_method("has_matches", "attachment_opened")
    didnt_open_attachment = _message_method("has_no_matches", "attachment_opened")
    unsubscribed = _message_method("has_matches", "unsubscribed")
    complained = _message_method("has_matches", "complained")
    bounced = _message_method("has_matches", "bounced")


class _InteractionFilter:
    def __init__(self, type_condition, url_condition=None, url_value=None):
        self.type_condition = type_condition  # has_any / has_none
        self.url_condition = url_condition  # equals / starts_with / contains
        self.url_value = url_value

    def as_dict(self, parent=None):
        d = {
            "type": "interactions",
            "subtype": "interactions",
            "occurrence_condition": "atleast_one",
            "interaction_type_condition": self.type_condition,
            "payload": {"occurrence_condition": {"type": self.type_condition}},
            "data_condition": "any",
        }
        if self.url_condition is not None:
            d["payload"]["field_conditions"] = {
                "kznjs_url": {"condition": self.url_condition, "value": self.url_value}
            }
            d["data_condition"] = self.url_condition
            d["timeframe_condition"] = "any"
            d["data_value"] = self.url_value
        return d


def _url_kwargs_to_condition(kwargs):
    conditions = {"equals", "starts_with", "contains"}
    if not kwargs:
        return None, None
    if len(kwargs) != 1 or next(iter(kwargs)) not in conditions:
        raise ValueError(f"pass at most one of: {', '.join(sorted(conditions))}=<url>")
    return next(iter(kwargs.items()))


class Interactions:
    """Contact "Interactions" filter category (contacts only)."""

    @staticmethod
    def has_interaction_at_url(**kwargs):
        """Interactions.has_interaction_at_url(contains="example.com") or no kwargs for any URL"""
        condition, value = _url_kwargs_to_condition(kwargs)
        return _InteractionFilter("has_any", condition, value)

    @staticmethod
    def no_interaction_at_url(**kwargs):
        condition, value = _url_kwargs_to_condition(kwargs)
        return _InteractionFilter("has_none", condition, value)


# ---------------------------------------------------------------------------
# Category filters available on all objects (custom objects + contacts)
# ---------------------------------------------------------------------------


_UTM_TYPES = {"source", "campaign", "medium", "term", "content"}


class _LeadSourceFilter:
    def __init__(
        self,
        condition_type,
        condition_value,
        source_type,
        source=None,
        utm_type="source",
    ):
        self.condition_type = condition_type
        self.condition_value = condition_value
        self.source_type = source_type
        self.source = source
        if utm_type not in _UTM_TYPES:
            raise ValueError(
                f"utm_type must be one of: {', '.join(sorted(_UTM_TYPES))}"
            )
        self.utm_type = utm_type

    def as_dict(self, parent=None):
        payload = {
            "condition_type": self.condition_type,
            "condition_value": self.condition_value,
            "source_type": self.source_type,
        }
        if self.source is not None:
            # for utm/custom sources the sub-condition is keyed by the UTM
            # component being matched (source/campaign/medium/term/content)
            payload[self.utm_type] = self.source
        return {"type": "lead_sources", "subtype": "lead_sources", "payload": payload}


def _source_condition(equals=None, no_value=False):
    """Build the utm/custom sub-condition dict."""
    if equals is not None:
        return {"condition": "equals", "value": equals}
    if no_value:
        return {"condition": "none"}
    return {"condition": "any"}


class LeadSources:
    """
    "Lead Sources" filter category.

    source_type is one of: direct_traffic, organic_search, site_referral,
    google_ads, social, utm, custom.

    For utm/custom sources, narrow by a UTM component with utm_type=
    ("source", "campaign", "medium", "term" or "content"; default "source")
    and equals=/no_value=:

        LeadSources.first_source_is("utm", equals="newsletter_link")
        LeadSources.first_source_is("utm", utm_type="campaign", no_value=True)
        LeadSources.first_source_is("custom", equals="partner_referral")
        LeadSources.last_source_is_not("utm")  # any UTM
    """

    @staticmethod
    def _make(condition_type, condition_value, source_type, utm_type, equals, no_value):
        source = None
        if source_type in {"utm", "custom"}:
            source = _source_condition(equals, no_value)
        elif equals is not None or no_value:
            raise ValueError(
                f"equals=/no_value= only apply to 'utm' and 'custom' sources, not {source_type!r}"
            )
        return _LeadSourceFilter(
            condition_type, condition_value, source_type, source, utm_type
        )

    @classmethod
    def first_source_is(
        cls, source_type, utm_type="source", equals=None, no_value=False
    ):
        return cls._make(
            "first_lead_source", True, source_type, utm_type, equals, no_value
        )

    @classmethod
    def first_source_is_not(
        cls, source_type, utm_type="source", equals=None, no_value=False
    ):
        return cls._make(
            "first_lead_source", False, source_type, utm_type, equals, no_value
        )

    @classmethod
    def last_source_is(
        cls, source_type, utm_type="source", equals=None, no_value=False
    ):
        return cls._make(
            "last_lead_source", True, source_type, utm_type, equals, no_value
        )

    @classmethod
    def last_source_is_not(
        cls, source_type, utm_type="source", equals=None, no_value=False
    ):
        return cls._make(
            "last_lead_source", False, source_type, utm_type, equals, no_value
        )

    @classmethod
    def any_source_is(cls, source_type, utm_type="source", equals=None, no_value=False):
        return cls._make(
            "any_lead_source", True, source_type, utm_type, equals, no_value
        )

    @classmethod
    def no_source_is(cls, source_type, utm_type="source", equals=None, no_value=False):
        return cls._make(
            "any_lead_source", False, source_type, utm_type, equals, no_value
        )


def _by_dict(by):
    if by is None:
        return {"team_member": None, "which": None}
    return {"team_member": True, "which": by}


class _LoggedActivityFilter:
    def __init__(
        self, submitted, activity_id=None, within_days=None, between=None, by=None
    ):
        self.submitted = submitted
        self.activity_id = activity_id
        self.within_days = within_days
        self.between = between
        self.by = by

    def as_dict(self, parent=None):
        d = {"type": "activities", "subtype": "activity"}
        if self.activity_id is None:
            d["activity_type"] = "any"
        else:
            d["activity_type"] = "specific"
            d["activity_object_id"] = self.activity_id
        payload = {"submitted": self.submitted}
        if self.within_days is not None:
            payload["time"] = {"past": True, "days": str(self.within_days)}
        elif self.between is not None:
            payload["time"] = {
                "date_range": [_format_date_value(v) for v in self.between]
            }
        elif self.submitted:
            payload["time"] = {"past": None, "days": None}
        payload["by"] = _by_dict(self.by)
        d["payload"] = payload
        return d


class LoggedActivities:
    """
    "Logged Activities" filter category. activity_id is the activity's uuid
    (Any Activity when omitted); by= is "is_me" or an employee uuid.
    """

    @staticmethod
    def submitted(activity_id=None, within_days=None, between=None, by=None):
        return _LoggedActivityFilter(True, activity_id, within_days, between, by)

    @staticmethod
    def not_submitted(activity_id=None, within_days=None, between=None, by=None):
        return _LoggedActivityFilter(False, activity_id, within_days, between, by)


class _ScheduledActivityFilter:
    def __init__(
        self,
        scheduled_condition,
        activity_id=None,
        n_days=None,
        date_range=None,
        assigned_to=None,
    ):
        self.scheduled_condition = scheduled_condition
        self.activity_id = activity_id
        self.n_days = n_days
        self.date_range = date_range
        self.assigned_to = assigned_to

    def as_dict(self, parent=None):
        d = {"type": "scheduled_activities", "subtype": "scheduled_activities"}
        if self.activity_id is None:
            d["activity_type"] = "any"
        else:
            d["activity_type"] = "specific"
            d["activity_object_id"] = self.activity_id
        d["scheduled_condition"] = self.scheduled_condition
        if self.n_days is not None:
            d["n_days"] = str(self.n_days)
        if self.date_range is not None:
            d["date_range"] = [_format_date_value(v) for v in self.date_range]
        if self.assigned_to is None:
            d["assigned_condition"] = "any_member"
        else:
            d["assigned_condition"] = "specific_member"
            d["assigned_id"] = self.assigned_to
        return d


class ScheduledActivities:
    """
    "Scheduled Activities" filter category. assigned_to= is "is_me" or an
    employee uuid; activity_id is an activity uuid (Any Activity when omitted).
    """

    @staticmethod
    def scheduled_any_time(activity_id=None, assigned_to=None):
        return _ScheduledActivityFilter(
            "any_time", activity_id, assigned_to=assigned_to
        )

    @staticmethod
    def not_scheduled(activity_id=None, assigned_to=None):
        return _ScheduledActivityFilter(
            "not_scheduled", activity_id, assigned_to=assigned_to
        )

    @staticmethod
    def scheduled_within_days(n_days, activity_id=None, assigned_to=None):
        return _ScheduledActivityFilter(
            "within_n_days", activity_id, n_days=n_days, assigned_to=assigned_to
        )

    @staticmethod
    def due_between(start, end, activity_id=None, assigned_to=None):
        return _ScheduledActivityFilter(
            "between", activity_id, date_range=(start, end), assigned_to=assigned_to
        )

    @staticmethod
    def overdue_more_than_days(n_days, activity_id=None, assigned_to=None):
        return _ScheduledActivityFilter(
            "overdue_more_than_n_days",
            activity_id,
            n_days=n_days,
            assigned_to=assigned_to,
        )


class _TeamInteractionFilter:
    def __init__(self, interacted, member=None, within_days=None):
        self.interacted = interacted
        self.member = member
        self.within_days = within_days

    def as_dict(self, parent=None):
        d = {"type": "association", "interacted": self.interacted, "subtype": "team"}
        if self.member is not None:
            d["with"] = self.member
        if self.within_days is None:
            d["time_past"] = "None_True"
        else:
            d["time_past"] = "True_True"
            d["past_n_days"] = str(self.within_days)
        return d


class TeamInteractions:
    """
    "Team Interactions" filter category. member= is "is_me" or an employee
    uuid (Any Team Member when omitted).
    """

    @staticmethod
    def interacted_with(member=None, within_days=None):
        return _TeamInteractionFilter(True, member, within_days)

    @staticmethod
    def not_interacted_with(member=None, within_days=None):
        return _TeamInteractionFilter(False, member, within_days)


class _AgenticWorkflowFilter:
    def __init__(self, status, time_period=None, workflow=...):
        self.status = status
        self.time_period = time_period
        self.workflow = workflow  # Ellipsis means "Any Agentic Workflow"

    def as_dict(self, parent=None):
        d = {"type": "automation2", "subtype": "automation"}
        if self.workflow is not ...:
            d["automation_id"] = self._workflow_id(self.workflow)
        d["status"] = self.status
        if self.time_period is not None:
            d["time_period"] = self.time_period
        return d

    @staticmethod
    def _workflow_id(value):
        if _is_uuid(value):
            return value
        client = get_cx_client()
        obj_id = get_cx_obj_id()
        workflows = client.get_agentic_workflows(obj_id)
        for workflow in workflows:
            if workflow["api_name"] == value:
                return workflow["id"]
        api_names = ", ".join(sorted(w["api_name"] for w in workflows)) or "(none)"
        raise ValueError(
            f"Unknown agentic workflow {value!r}. Reference workflows by uuid or "
            f"api_name. Available api_names: {api_names}"
        )


def _workflow_status_method(status, time_period=None):
    def method(self):
        return _AgenticWorkflowFilter(status, time_period, workflow=self.workflow)

    return method


class AgenticWorkflows:
    """
    "Agentic Workflows" filter category (formerly automations).

    Pass a workflow api_name or uuid to filter on a specific workflow, or the
    ellipsis literal for "Any Agentic Workflow":

        AgenticWorkflows("my_workflow_api_name").is_active()
        AgenticWorkflows(...).is_active()
    """

    def __init__(self, workflow):
        self.workflow = workflow

    is_active = _workflow_status_method("active")
    is_paused = _workflow_status_method("paused")
    is_inactive = _workflow_status_method("inactive")
    completed = _workflow_status_method("completed")
    cancelled = _workflow_status_method("cancelled")
    paused_on_failure = _workflow_status_method("paused_on_failure")
    was_never_active = _workflow_status_method("never")
    was_started = _workflow_status_method("was_started", "any_time")
    was_not_started = _workflow_status_method("was_not_started", "any_time")

    def status_any_of(self, *statuses):
        return _AgenticWorkflowFilter(list(statuses), workflow=self.workflow)


class _RelatedObjectFilter:
    def __init__(self, relationship_field, group, related_object=None):
        self.relationship_field = relationship_field
        self.group = group
        self.related_object = related_object

    def as_dict(self, parent=None):
        client = get_cx_client()
        obj_id = get_cx_obj_id()
        field = client.get_field(obj_id, self.relationship_field)
        if isinstance(self.group, dict):
            value = self.group
        elif self.related_object is not None:
            # the nested filters' field lookups run against the RELATED object
            with filter_context(self.related_object, client=client):
                value = self.group.as_dict()
        else:
            value = self.group.as_dict()
        return {
            "type": "related_object",
            "field_id": field["id"],
            "condition": "custom_filter",
            "subtype": "related_object_filter",
            "next_class_key": "fields",
            "value": value,
        }


class RelatedObject:
    """
    "Related Object" filter category: filter records by a nested filter on the
    records related through a relationship field.

    Pass related_object= (api_name or id of the related object) so the nested
    group's field lookups resolve against the related object:

        RelatedObject.has_filters(
            "primary_contact_record_0fe888",
            Any(Field("first_name") == "Bob"),
            related_object="client_client",
        )
    """

    @staticmethod
    def has_filters(relationship_field, group, related_object=None):
        return _RelatedObjectFilter(relationship_field, group, related_object)


class _FormFilter:
    def __init__(
        self, type_, subtype, form_id, submitted_condition, n_days=None, answer=None
    ):
        self.type = type_
        self.subtype = subtype
        self.form_id = form_id
        self.submitted_condition = submitted_condition
        self.n_days = n_days
        self.answer = answer

    def as_dict(self, parent=None):
        # The UI duplicates form_id/type/subtype at the top level and inside
        # payload; reproduce that shape exactly.
        payload = {
            "form_id": self.form_id,
            "type": self.type,
            "subtype": self.subtype,
            "submitted_condition": self.submitted_condition,
        }
        if self.n_days is not None:
            payload["n_days_value"] = str(self.n_days)
        if self.answer is None:
            payload["submission"] = "null"  # the literal string, as the UI sends it
        else:
            field_id, condition, value = self.answer
            payload["submission"] = "with_specific_answer"
            payload["field_id"] = field_id
            payload["answer"] = {
                "field_id": field_id,
                "condition": condition,
                "value": value,
            }
            payload["condition"] = condition
            payload["value"] = value
        return {
            "form_id": self.form_id,
            "type": self.type,
            "subtype": self.subtype,
            "payload": payload,
        }


class Forms:
    """
    "Forms" filter category. form_id is the form's uuid. answer= optionally
    narrows to a specific submitted answer as a (form_field_id, condition,
    value) tuple, e.g. ("<field-uuid>", "contains", "Alaska").
    """

    _TYPE = "forms_v2"
    _SUBTYPE = "form"

    @classmethod
    def submitted_any_time(cls, form_id, answer=None):
        return _FormFilter(
            cls._TYPE, cls._SUBTYPE, form_id, "submitted_any_time", answer=answer
        )

    @classmethod
    def submitted_within_days(cls, form_id, n_days, answer=None):
        return _FormFilter(
            cls._TYPE,
            cls._SUBTYPE,
            form_id,
            "submitted_past_n_days",
            n_days=n_days,
            answer=answer,
        )

    @classmethod
    def not_submitted_within_days(cls, form_id, n_days, answer=None):
        return _FormFilter(
            cls._TYPE,
            cls._SUBTYPE,
            form_id,
            "submitted_not_past_n_days",
            n_days=n_days,
            answer=answer,
        )

    @classmethod
    def never_submitted(cls, form_id, answer=None):
        return _FormFilter(
            cls._TYPE, cls._SUBTYPE, form_id, "never_submitted", answer=answer
        )


class Surveys(Forms):
    """ "Surveys" filter category — identical shape to Forms, different type tokens."""

    _TYPE = "surveys"
    _SUBTYPE = "survey"


class Options:
    def __init__(self, *values):
        self.values = values

    def __contains__(self, field):
        if isinstance(field, Field):
            condition = field.is_any_of(*self.values)
            # Store in thread-local storage using a stack to handle multiple operations
            if not hasattr(_local_filter_cx, "in_result_stack"):
                _local_filter_cx.in_result_stack = []
            _local_filter_cx.in_result_stack.append(condition)
            return True
        return False


# ---------------------------------------------------------------------------
# Output envelopes
#
# The same group grammar is wrapped differently by each consumer:
#   records search body:      {"query": [groups], "and": bool}
#   condition filter_config:  {"and": bool, "query": [groups+ids], "invalid": False}
#   dashlet custom_filters:   {"custom_filters": {"and": bool, "query": [groups+ids]}}
# ---------------------------------------------------------------------------


def _as_root_dict(expr):
    """Serialize an All/Any/condition to the root {"and": ..., "query": [...]} shape."""
    if isinstance(expr, dict):
        return expr
    d = expr.as_dict()
    if "query" not in d:  # bare condition -> wrap in a single AND group
        d = {"and": True, "query": [{"and": True, "filters": [d]}]}
    return d


def _with_group_ids(groups):
    """Group dicts with the sequential ids the UI (and condition steps) require."""
    return [{"id": f"query-{i}", **g} for i, g in enumerate(groups)]


def as_search_body(expr):
    """Records-search POST body: {"query": [...], "and": bool}."""
    d = _as_root_dict(expr)
    return {"query": d["query"], "and": d["and"]}


def as_filter_config(expr):
    """Automation condition-step ``filter_config`` (group ids required;
    ``value`` must never be null — guaranteed by the DSL's condition builders)."""
    d = _as_root_dict(expr)
    return {"and": d["and"], "query": _with_group_ids(d["query"]), "invalid": False}


def as_custom_filters(expr):
    """Dashlet ``custom_filters`` wrapper."""
    d = _as_root_dict(expr)
    return {"custom_filters": {"and": d["and"], "query": _with_group_ids(d["query"])}}


# ---------------------------------------------------------------------------
# JSON filter specs
#
# The DSL is Python-facing; CLI callers (and automation spec files) express
# filters as JSON instead. A spec is either a group or a condition:
#
#   {"all": [<spec>, ...]}   AND group          {"any": [...]}   OR group
#   {"field": "<api_name or uuid>", "op": "<op>", "value": <v>}
#   {"field": "<api_name or uuid>", "op": "<op>", "variable": "<name>"}
#   {"field": "<api_name or uuid>", "op": "<op>",
#    "record_variable_field": "<variable>.<field>"}
#   {"variable_value": "<name>", "op": "<op>",
#    "value": <v> | "record_variable_field": "<variable>.<field>"}
#   {"field": "stage", "op": "time_in_stage", "value": "<stage>",
#    "more_than"|"less_than": <int>[, "units": "days"|"hours"|"weeks"]}
#   {"field": "stage", "op": "entered_stage"|"left_stage", "value": "<stage>",
#    "<on|not_on|earlier_than|...>": "YYYY-MM-DD"}
#   {"field": "<date or date-time field>", "op": "within_past"|"within_future"|
#    "not_within_past"|"not_within_future", "days"|"hours": <int>}
#   {"variable_value": "<date or date-time variable>", "op": "within_past"|...,
#    "days"|"hours": <int>}
#   {"record_variable": "<variable>", "field": ..., "op": ..., ...}: any
#    field condition above, on the record in a record variable
#
# Field names, option labels, and tag names resolve to UUIDs exactly as in
# the DSL (the spec compiles TO the DSL). Ops with no value (is_blank,
# is_me, ...) omit "value"; list ops (is_any_of, between, ...) take a list.
# "variable" (condition and search steps only) compares the field to
# an automation variable instead of a literal, with the ops in _VARIABLE_OPS.
# "record_variable_field" and "variable_value" (the same steps only) take
# the ops in _COMPARISONS, and "variable_value" the relative date ops,
# _VARIABLE_BLANK_OPS, and "=" true/false on a boolean variable.
# "record_variable" (the same steps only) moves the field to a record
# variable's record.
# ---------------------------------------------------------------------------

_NO_VALUE_OPS = {
    "is_blank": lambda f: f.is_blank(),
    "not_blank": lambda f: f.not_blank(),
    "is_me": lambda f: f.is_me(),
    "is_checked": lambda f: f.is_checked(),
    "not_checked": lambda f: f.not_checked(),
}

_SCALAR_OPS = {
    "=": lambda f, v: f.equals(v),
    "!=": lambda f, v: f.not_equals(v),
    "<": lambda f, v: f < v,
    "<=": lambda f, v: f <= v,
    ">": lambda f, v: f > v,
    ">=": lambda f, v: f >= v,
    "contains": lambda f, v: f.contains(v),
    "not_contains": lambda f, v: f.not_contains(v),
    "starts_with": lambda f, v: f.startswith(v),
    "ends_with": lambda f, v: f.endswith(v),
    "not_starts_with": lambda f, v: f.not_startswith(v),
    "not_ends_with": lambda f, v: f.not_endswith(v),
    "month_equals": lambda f, v: f.month_equals(v),
}

_LIST_OPS = {
    "is_any_of": lambda f, v: f.is_any_of(*v),
    "not_any_of": lambda f, v: f.not_any_of(*v),
    "has_any": lambda f, v: f.has_any(*v),
    "has_all": lambda f, v: f.has_all(*v),
    "has_none": lambda f, v: f.has_none(*v),
    "between": lambda f, v: f.between(*v),
}

# The pipeline stage field's own ops: "value" is one stage, plus exactly one
# comparison key named like the DSL method's keyword arguments.
_TIME_IN_STAGE_UNITS = ("days", "hours", "weeks")
_STAGE_OP_COMPARISONS = {
    "time_in_stage": ("more_than", "less_than"),
    "entered_stage": tuple(Field._STAGE_COMPARISONS),
    "left_stage": tuple(Field._STAGE_COMPARISONS),
}
# What a field is compared to: one of these keys.
_COMPARED_TO = ("value", "variable", "record_variable_field")
# Each op's keys beyond field, op and those.
_OP_KEYS = {
    "time_in_stage": {"more_than", "less_than", "units"},
    "entered_stage": set(Field._STAGE_COMPARISONS),
    "left_stage": set(Field._STAGE_COMPARISONS),
    **dict.fromkeys(_RELATIVE_DATE_OPS, set(_RELATIVE_DATE_UNITS)),
}
_YYYY_MM_DD = re.compile(r"\d{4}-\d{2}-\d{2}")

VALID_SPEC_OPS = sorted(
    {
        *_NO_VALUE_OPS,
        *_SCALAR_OPS,
        *_LIST_OPS,
        *_STAGE_OP_COMPARISONS,
        *_RELATIVE_DATE_OPS,
    }
)

# Spec op -> wire condition.
_ARRAY_VARIABLE_OPS = {"is_any_of": "is_any_of", "not_any_of": "is_none_of"}
_STRING_VARIABLE_OPS = {"=": "=", "contains": "contains"}
_VARIABLE_OPS = {**_ARRAY_VARIABLE_OPS, **_STRING_VARIABLE_OPS}


def _spec_op_condition_map():
    """Map each JSON spec op name to the internal DSL condition token it
    produces. Building a FilterCondition doesn't touch the schema/client (that
    only happens in .as_dict()), so this needs no live env."""
    f = Field("_")
    mapping = {}
    for name, fn in _NO_VALUE_OPS.items():
        mapping[name] = fn(f).condition
    for name, fn in _SCALAR_OPS.items():
        mapping[name] = fn(f, "x").condition
    for name, fn in _LIST_OPS.items():
        mapping[name] = fn(f, ["x", "y"]).condition
    for name in _RELATIVE_DATE_OPS:
        mapping[name] = getattr(f, name)(days=1).condition
    return mapping


def field_type_ops(field_type=None):
    """Valid ``--filter`` spec ops per field type.

    Derived from ``_UI_SUPPORTED_CONDITIONS`` (the Kizen UI's own condition
    list) translated to the spec-level op names a JSON ``--filter`` actually
    uses — a single source of truth, so this can't drift from what
    :func:`render_search_filters` accepts. Pass a field_type to get just its
    ops; omit it for every known field type.

    Not covered: the "stage" field's own condition set (time_in_stage,
    entered_stage, left_stage) and the narrower override some default fields
    get (created, updated, owner, email_status) — see ``_STAGE_CONDITIONS`` /
    ``_DEFAULT_FIELD_CONDITION_OVERRIDES``.
    """
    # is_checked/not_checked are checkbox-only spelling of `= True`/`= False`;
    # excluded from the general reverse map so they don't bleed into every
    # other "=" (text, dropdown, ...) field type.
    _CHECKBOX_ONLY_OPS = {"is_checked", "not_checked"}
    condition_to_ops = {}
    for op, condition in _spec_op_condition_map().items():
        if op in _CHECKBOX_ONLY_OPS:
            continue
        condition_to_ops.setdefault(condition, []).append(op)

    def ops_for(conditions, extra=()):
        ops = set(extra)
        for condition in conditions:
            ops.update(condition_to_ops.get(condition, ()))
        return sorted(ops)

    def extras_for(ft):
        return _CHECKBOX_ONLY_OPS if ft == "checkbox" else ()

    if field_type is not None:
        if field_type not in _UI_SUPPORTED_CONDITIONS:
            raise ValueError(
                f"unknown field_type {field_type!r}. Known: "
                f"{', '.join(sorted(_UI_SUPPORTED_CONDITIONS))}"
            )
        return ops_for(_UI_SUPPORTED_CONDITIONS[field_type], extras_for(field_type))

    return {
        ft: ops_for(conditions, extras_for(ft))
        for ft, conditions in sorted(_UI_SUPPORTED_CONDITIONS.items())
    }


def from_spec(spec, variables=None):
    """Compile a JSON filter spec (see module comment above) to a DSL
    expression. Raises ValueError on malformed specs; UUID resolution and
    UI-supportability checks happen later, at serialization time.

    ``variables`` maps the automation's declared variable names to their
    ``{data_type, is_array[, data_subtype]}``. Only condition and
    search steps pass it; without it a ``"variable"``, ``"variable_value"``,
    ``"record_variable"`` or ``"record_variable_field"`` key is rejected."""
    if not isinstance(spec, dict):
        raise ValueError(
            f"filter spec must be a JSON object, got {type(spec).__name__}"
        )

    if "all" in spec or "any" in spec:
        if len(spec) != 1:
            raise ValueError('a group must be exactly {"all": [...]} or {"any": [...]}')
        ((kind, children),) = spec.items()
        if not isinstance(children, list) or not children:
            raise ValueError(f'"{kind}" must be a non-empty list of specs')
        group_cls = All if kind == "all" else Any
        return group_cls(*[from_spec(c, variables) for c in children])

    if "variable_value" in spec:
        return _variable_value_condition(spec, variables)

    if "field" in spec:
        op = spec.get("op")
        allowed = {
            "field",
            "op",
            "record_variable",
            *_COMPARED_TO,
            *_OP_KEYS.get(op, ()),
        }
        unknown = set(spec) - allowed
        if unknown:
            raise ValueError(f"unknown keys in condition: {sorted(unknown)}")
        _one_compared_to(spec)
        record_variable = None
        if "record_variable" in spec:
            _need_variables(variables)
            record_variable = _single_record_variable(
                spec["record_variable"], variables
            )
        condition = _field_condition(op, spec, variables)
        condition.record_variable = record_variable
        return condition

    raise ValueError(
        f'filter spec must contain "all", "any", or "field" (got keys: {sorted(spec)})'
    )


def _field_condition(op, spec, variables):
    if op in _RELATIVE_DATE_OPS:
        _takes_no_compared_to(op, spec)
        return getattr(Field(spec["field"]), op)(
            days=spec.get("days"), hours=spec.get("hours")
        )
    if "variable" in spec:
        return _variable_condition(spec, variables)
    if "record_variable_field" in spec:
        _need_variables(variables)
        return FilterCondition(
            spec["field"],
            op,
            None,
            record_variable_field=_record_variable(
                spec["record_variable_field"], variables
            ),
        )
    field = Field(spec["field"])
    if op in _STAGE_OP_COMPARISONS:
        return _stage_condition(field, op, spec)
    if op in _NO_VALUE_OPS:
        if "value" in spec:
            raise ValueError(f'op "{op}" takes no "value"')
        return _NO_VALUE_OPS[op](field)
    if op in _SCALAR_OPS:
        if "value" not in spec:
            raise ValueError(f'op "{op}" requires a "value"')
        return _SCALAR_OPS[op](field, spec["value"])
    if op in _LIST_OPS:
        if not isinstance(spec.get("value"), list):
            raise ValueError(f'op "{op}" requires a list "value"')
        return _LIST_OPS[op](field, spec["value"])
    raise ValueError(f"unknown op {op!r}. Valid ops: {', '.join(VALID_SPEC_OPS)}")


def _stage_condition(field, op, spec):
    """time_in_stage / entered_stage / left_stage, validated against the
    values the server accepts (confirmed live 2026-10-30)."""
    if "value" not in spec:
        raise ValueError(f'op "{op}" requires a "value"')
    stage = spec["value"]
    if isinstance(stage, list):
        raise ValueError(f'op "{op}" takes one stage in "value", not a list')
    comparisons = _STAGE_OP_COMPARISONS[op]
    given = [k for k in comparisons if k in spec]
    if len(given) != 1:
        raise ValueError(f'op "{op}" takes exactly one of: {", ".join(comparisons)}')
    (key,) = given
    amount = spec[key]

    if op == "time_in_stage":
        if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
            raise ValueError(
                f'op "{op}": {key} must be a whole number of days, hours or '
                f"weeks, got {json.dumps(amount)}"
            )
        units = spec.get("units", "days")
        if units not in _TIME_IN_STAGE_UNITS:
            raise ValueError(
                f'op "{op}": units must be one of '
                f"{', '.join(_TIME_IN_STAGE_UNITS)}, got {json.dumps(units)}"
            )
        return field.time_in_stage(stage, units=units, **{key: amount})

    if not (isinstance(amount, str) and _is_yyyy_mm_dd(amount)):
        raise ValueError(
            f'op "{op}": {key} must be a date as YYYY-MM-DD, got {json.dumps(amount)}'
        )
    return getattr(field, op)(stage, **{key: amount})


def _takes_no_compared_to(op, spec):
    for key in _COMPARED_TO:
        if key in spec:
            raise ValueError(f'op "{op}" takes days or hours, not "{key}"')


def _is_yyyy_mm_dd(value):
    if not _YYYY_MM_DD.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _one_compared_to(spec):
    if sum(k in spec for k in _COMPARED_TO) > 1:
        raise ValueError(
            'a condition takes one of "value", "variable" or "record_variable_field"'
        )


def _need_variables(variables):
    if variables is None:
        raise ValueError(
            '"variable", "variable_value", "record_variable" and '
            '"record_variable_field" use automation variables and only work in '
            "a condition, search_records or find_single_record step's "
            "filter_config"
        )


def _single_record_variable(name, variables):
    """The declaration of record variable ``name``, with its ``name``."""
    decl = variables.get(name) if isinstance(name, str) else None
    if decl is None:
        raise VariableReferenceError(
            f"variable '{name}' isn't declared in this automation"
        )
    if decl.get("data_type") != "entity" or decl.get("is_array"):
        raise VariableReferenceError(
            f"variable '{name}' doesn't hold one record, so it has no fields to compare"
        )
    return {"name": name, **decl}


def _record_variable(ref, variables):
    """The declaration of the record variable ``"<variable>.<field>"``
    names, with its ``name`` and ``field``."""
    name, _, field = ref.partition(".") if isinstance(ref, str) else ("", "", "")
    if not (name and field):
        raise ValueError(
            f"record_variable_field '{ref}' names a record variable and its "
            'field, as "<variable>.<field>"'
        )
    return {**_single_record_variable(name, variables), "field": field}


def _variable_value_condition(spec, variables):
    _need_variables(variables)
    op = spec.get("op")
    allowed = {"variable_value", "op", "value", "record_variable_field"}
    if op in _RELATIVE_DATE_OPS or op in _VARIABLE_BLANK_OPS:
        allowed.update(_RELATIVE_DATE_UNITS)
    unknown = set(spec) - allowed
    if unknown:
        raise ValueError(f"unknown keys in condition: {sorted(unknown)}")
    if op in _VARIABLE_BLANK_OPS and set(spec) - {"variable_value", "op"}:
        raise ValueError(f'op "{op}" takes no "value"')
    _one_compared_to(spec)
    name = spec["variable_value"]
    if not isinstance(name, str) or name not in variables:
        raise VariableReferenceError(
            f"variable '{name}' isn't declared in this automation"
        )
    variable = {"name": name, **variables[name]}
    if op in _VARIABLE_BLANK_OPS:
        return VariableValue(variable, op)
    if op in _RELATIVE_DATE_OPS:
        _takes_no_compared_to(op, spec)
        value = _relative_value(op, spec.get("days"), spec.get("hours"))
        return VariableValue(variable, op, value)
    if "record_variable_field" in spec:
        rvf = _record_variable(spec["record_variable_field"], variables)
        return VariableValue(variable, spec.get("op"), record_variable_field=rvf)
    value = spec.get("value")
    # A boolean variable's value, and a bool on another kind, are checked
    # with its kind at serialization.
    is_boolean = variable["data_type"] == "boolean" and not variable.get("is_array")
    if not (isinstance(value, (str, int, float)) or is_boolean):
        raise ValueError(
            '"variable_value" takes a string or number "value", or a '
            '"record_variable_field"'
        )
    return VariableValue(variable, spec.get("op"), value)


def _variable_condition(spec, variables):
    _need_variables(variables)
    op = spec.get("op")
    if op not in _VARIABLE_OPS:
        raise ValueError(
            f'op {op!r} can\'t compare to a "variable". Use one of: '
            f"{', '.join(_VARIABLE_OPS)}"
        )
    name = spec["variable"]
    if not isinstance(name, str) or not name:
        raise ValueError('"variable" must be a variable name')
    if name not in variables:
        arrays = sorted(n for n, v in variables.items() if v.get("is_array"))
        raise VariableReferenceError(
            f"variable '{name}' isn't declared in this automation "
            f"(declared arrays: {', '.join(arrays) or 'none'})"
        )
    return FilterCondition(
        spec["field"],
        _VARIABLE_OPS[op],
        None,
        variable={"name": name, **variables[name]},
    )


def render_search_filters(spec, object_api_name, client=None):
    """CLI entry point: JSON filter -> list of filter groups for records search.

    A spec with a top-level "query" key is treated as already-rendered Kizen
    filter groups and passed through (after normalization); otherwise it is
    compiled via :func:`from_spec` with lookups against ``object_api_name``.
    """
    if "query" in spec:
        return normalize_filter_config(spec)["query"]
    with filter_context(object_api_name, client=client):
        return as_search_body(from_spec(spec))["query"]


def normalize_filter_config(cfg):
    """Validate/normalize a raw filter-config dict (condition steps, dashlets).

    Ensures the {"and", "query": [{"id", "and", "filters": [...]}]} structure,
    assigns missing sequential group ids, and rejects null clause values (the
    API 400s on them). Existing ids and unknown clause keys pass through.
    """
    if not isinstance(cfg, dict) or not isinstance(cfg.get("query"), list):
        raise ValueError('filter config must be a dict with a "query" list')
    groups = []
    for i, group in enumerate(cfg["query"]):
        if not isinstance(group, dict) or not isinstance(group.get("filters"), list):
            raise ValueError(f'query[{i}] must be a dict with a "filters" list')
        for j, clause in enumerate(group["filters"]):
            if not isinstance(clause, dict):
                raise ValueError(f"query[{i}].filters[{j}] must be a dict")
            if "value" in clause and clause["value"] is None:
                raise ValueError(
                    f'query[{i}].filters[{j}] has null "value" — the API rejects '
                    'null; use false for blank checks or "" for empty text'
                )
        groups.append(
            {
                "id": group.get("id") or f"query-{i}",
                **{k: v for k, v in group.items() if k != "id"},
            }
        )
    return {
        "and": cfg.get("and", True),
        "query": groups,
        "invalid": cfg.get("invalid", False),
    }
