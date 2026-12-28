"""Merge-field markup: ``{{ ns.field }}`` -> the ``<span class="kzn-merge-field">``
wrapper Kizen's builder UI writes and resolves at send time.

A bare ``{{ ns.field }}`` token is *not* the wire/authoring format — it is
inert text. Every real merge field the Kizen UI has ever produced (automation
notify steps, `call_llm`/`file_content_extraction` prompts, dashboard static
text, email templates) wraps the token in this span, confirmed live
2026-08-26 from two `cli-testing` captures (an email template and an
automation)::

    <span class="kzn-merge-field"
          data-merge-field-fallback-label="Stage"
          data-merge-field-relationship="object_with_workflow.stage"
          data-merge-field-objectname="object with workflow">{{ object_with_workflow.stage }}</span>

Both captures agreed on every rule below. `data-merge-field-objectname` is
present **only** when the namespace is a real custom object's api_name (its
value is that object's *display* name, not the api_name) — never for the
fixed reserved namespaces. Attribute order is always fallback-label,
relationship, objectname.

This module owns token parsing, span rendering, namespace classification,
and :data:`TEXT_SITES`, the form each step's text takes for the trigger
record's fields. It does **not** know how to look up live field or object
display names — callers hand that in as small resolver callables, so this
module has no dependency on any particular caller's types (in particular,
no dependency on automation types — an email-template emitter can drive it
too). A resolver that can't answer for a given token returns ``None``; the
module then applies its own best-effort fallback rather than leaving the
token unrendered.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from dataclasses import dataclass

from kizen_builder.api.schema import CONTACTS_IDENTIFIER

# One or more dot-separated segments after the namespace. The earlier
# two-segment-only pattern silently failed to match relationship-hop tokens
# like `custom_objects.primary_document_record.id` (real example:
# tests/fixtures/automations/activity_logged_schedule_activity.raw.json) —
# `finditer` skipped them entirely, so the literal `{{ ... }}` text fell
# through to `html.escape` and rendered as visible braces in the recipient's
# message. Never narrow this back to exactly one field segment.
MERGE_FIELD_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)\s*\}\}")

# A token already wrapped in the span (as the builder UI writes it, or as
# a spec author copied it from a read). `render` keeps it as written, but
# only with the attributes Kizen writes; any other span is escaped.
_WRAPPED_RE = re.compile(
    r'<span class="kzn-merge-field"(?:\s+data-merge-field-[a-z-]+="[^"<>]*")*\s*>\s*'
    r"\{\{\s*[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+\s*\}\}\s*</span>"
)
_RENDER_RE = re.compile(f"{_WRAPPED_RE.pattern}|{MERGE_FIELD_RE.pattern}")

# The fixed set of namespace tokens that are *not* a custom object's
# api_name — confirmed live 2026-08-26 (`business`, `team_member`, `contact`,
# `automation_variable`) plus `entity_record`/`custom_objects`, the two
# pseudo-tokens `tools/planners/automations.py` already used for "the
# triggering record" and "the automation's own target_object", and
# `automation_history`, whose labels vary by containing automation
# (`merge-field-markup-captured-live.md`) — it is reserved because it has no
# queryable live metadata source, not because its labels are stable.
# `integration_secret` and `business_variable` are the webhook-header
# namespaces: the UI's 2026-10-27 capture of an `integration_secret` header
# carries no `objectname`, and its label is the secret's description.
#
# This must be an explicit allowlist, not "did a live object lookup for this
# token succeed" — `contact` is itself a real, live-queryable object api_name
# but is reserved and carries no `objectname` per the live capture; lookup
# success would misclassify it as a custom object.
RESERVED_NAMESPACES = frozenset(
    {
        "entity_record",
        "custom_objects",
        "team_member",
        "business",
        "contact",
        "automation_variable",
        "automation_history",
        "integration_secret",
        "business_variable",
    }
)


def record_namespaces(target_object: str | None) -> frozenset[str]:
    """The fixed namespaces that name the trigger record's own fields on an
    automation of ``target_object``. `contacts` does so only on Contacts, so
    it isn't in :data:`RESERVED_NAMESPACES`."""
    own = frozenset({"entity_record", "custom_objects"})
    if target_object == CONTACTS_IDENTIFIER:
        own |= {"contacts", "contact"}
    return own


@dataclass(frozen=True)
class TextSite:
    """Where a step's text carries merge fields, and how that step's own
    picker names a field of the trigger record: ``record_namespace``, or on
    Contacts the first of ``contact_namespaces``, whose others also render.
    ``text`` is the plain text and ``html`` the HTML the builder's editor
    reads, both dotted from the step, with ``[]`` fanning out over a list.
    They share a parent; a ``schedule_activity`` note is one key holding the
    HTML."""

    step_type: str
    text: str
    html: str
    record_namespace: str
    label: str
    contact_namespaces: tuple[str, ...] = ("contacts",)

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.text, self.html)))

    def namespaces(self, target_object: str) -> tuple[str, ...]:
        """The namespaces this text takes for the trigger record's fields on
        an automation of ``target_object``, the picker's own first."""
        if target_object == CONTACTS_IDENTIFIER:
            return self.contact_namespaces
        return (self.record_namespace,)


# Confirmed live 2026-11-25: what each step's picker writes, and runs of
# the other forms. In a prompt they fail the step; in a static source or a
# note they come out blank. The text step's form is the one its editor
# accepts, and create_related_entity's is what UI-built automations hold.
# A notify email's body is a message resource, not step text.
# `contact_namespaces` is read from the Kizen server and web app source
# (2026-12-24), not run.
TEXT_SITES: tuple[TextSite, ...] = (
    TextSite(
        "call_llm",
        "action_call_llm.prompt",
        "action_call_llm.html_prompt",
        "custom_objects",
        "a call_llm prompt",
    ),
    TextSite(
        "condition",
        "step_condition.llm_decision.prompt",
        "step_condition.llm_decision.html_prompt",
        "custom_objects",
        "a condition's llm_decision prompt",
    ),
    TextSite(
        "file_content_extraction",
        "action_file_content_extraction.prompt",
        "action_file_content_extraction.html_prompt",
        "custom_objects",
        "a file_content_extraction prompt",
    ),
    TextSite(
        "audio_transcription",
        "action_audio_transcription.prompt",
        "action_audio_transcription.html_prompt",
        "custom_objects",
        "an audio_transcription prompt",
    ),
    TextSite(
        "initialize_variable",
        "action_initialize_variable.sources[].value",
        "action_initialize_variable.sources[].value_html",
        "custom_objects",
        "an initialize_variable source",
    ),
    TextSite(
        "update_variable",
        "action_update_variable.sources[].value",
        "action_update_variable.sources[].value_html",
        "custom_objects",
        "an update_variable source",
    ),
    TextSite(
        "schedule_activity",
        "action_schedule_activity.note",
        "action_schedule_activity.note",
        "custom_objects",
        "a schedule_activity note",
    ),
    TextSite(
        "notify_member_via_text",
        "action_notify_member_via_text.content",
        "action_notify_member_via_text.html_content",
        "entity_record",
        "a notify_member_via_text message",
        ("contact",),
    ),
    TextSite(
        "create_related_entity",
        "action_create_related_entity.new_entity_name",
        "action_create_related_entity.new_entity_name_html",
        "entity_record",
        "a create_related_entity name",
        ("contact", "entity_record"),
    ),
)

# Labels Kizen stores for reserved-namespace fields that are not reachable by
# any casing transform of the field's api_name. `Zip/Postal Code` cannot be
# derived from `postal_code`, and `Business Primary Name` cannot be derived
# from `primary_marketing_contact_name` by any prefix rule either. A static
# table is only defensible for namespaces with no queryable live metadata at
# all — `business`, `team_member`, `automation_variable` (handled separately
# above). It is NOT valid for `automation_history`: the live capture shows
# the same token (`automation_history.execution_id`,
# `automation_history.automation_id`) carrying different stored labels in
# different automations (`"Automation Execution ID"` in three committed
# fixtures vs. `"Agentic Workflow Execution ID"` in `kitchen_sink_triggers`
# and in live capture), so no single value belongs here — see
# merge-field-markup-captured-live.md's "label is NOT a function of the
# token" finding.
#
# For `business`/`team_member` this table IS complete, not a sample: every
# entry in the email builder's Business and Team Member merge-field pickers
# was inserted into a template and read back on 2026-08-26, and the counts
# match the pickers exactly (12 and 5). These labels cannot be derived or
# fetched — `GET /api/docs/schema`'s `Business` component lists 40 properties
# (not these 12, and missing `country_code`/`state_code` entirely), and no
# merge-field catalog endpoint exists (0 of 564 schema paths match "merge").
# The picker is curated. Adding to this table means capturing from the UI.
_KNOWN_LABELS: dict[tuple[str, str], str] = {
    # Complete Business picker, confirmed live 2026-08-26
    # (merge-field-markup-captured-live.md). Six of these are unreachable by
    # any `"Business " + title(api_name)` rule, which is why the whole list is
    # pinned rather than a prefix rule with exceptions.
    ("business", "name"): "Business Name",
    ("business", "reply_to_email"): "Business Notification Email",
    ("business", "phone"): "Business Phone",
    ("business", "street_address"): "Business Street Address",
    ("business", "country"): "Business Country",
    ("business", "country_code"): "Business Country Code",
    ("business", "state"): "Business State/Province",
    ("business", "state_code"): "Business State/Province Code",
    ("business", "city"): "Business City",
    ("business", "postal_code"): "Business Zip/Postal Code",
    ("business", "primary_marketing_contact_name"): "Business Primary Name",
    ("business", "primary_marketing_contact_email"): "Business Primary Email",
    # Complete Team Member picker, same capture.
    ("team_member", "first_name"): "Team Member First Name",
    ("team_member", "last_name"): "Team Member Last Name",
    ("team_member", "email"): "Team Member Email",
    ("team_member", "phone"): "Team Member Phone",
    ("team_member", "signature"): "Team Member Signature",
}

# Namespaces whose picker list is fully captured in `_KNOWN_LABELS` above.
# A token in one of these that is NOT in the table was hand-authored rather
# than picked, so it still gets the namespace prefix — `Business Timezone`
# beats a bare `Timezone`, which would read as a field of the wrong object.
_LABEL_PREFIXES = {"business": "Business", "team_member": "Team Member"}

ResolveLabel = Callable[[str, str], "str | None"]
ResolveObjectName = Callable[[str], "str | None"]


def _fallback_label(namespace: str, field_path: str) -> str:
    """The label to use when no resolver answers for this token.

    Three tiers, in order:

    1. `automation_variable.<name>` is a confirmed special case: Kizen does
       not title-case these at all — the label is the literal variable name
       as authored (`tests/fixtures/automations/llm_comparison.raw.json`,
       `on_or_around_date_goto.raw.json`).
    2. An exact captured label from :data:`_KNOWN_LABELS`, which holds the
       complete `business`/`team_member` picker lists.
    3. A title-cased reading of the field path, prefixed with the namespace's
       display name for namespaces in :data:`_LABEL_PREFIXES`. This tier is a
       readable guess, **not** a verified value — it is only reached by a
       hand-authored token outside the picker lists, or by an
       `entity_record` pseudo-field the live resolver could not answer.
    """
    if namespace == "automation_variable":
        return field_path
    known = _KNOWN_LABELS.get((namespace, field_path))
    if known is not None:
        return known
    words = field_path.replace("_", " ").replace(".", " ").title()
    prefix = _LABEL_PREFIXES.get(namespace)
    return f"{prefix} {words}" if prefix else words


def render(
    text: str,
    *,
    resolve_label: ResolveLabel | None = None,
    resolve_objectname: ResolveObjectName | None = None,
) -> str:
    """Render ``{{ ns.field }}``/``{{ ns.rel.field }}`` tokens in ``text``
    into ``<span class="kzn-merge-field">`` markup; everything else is
    HTML-escaped around them. A token already inside a well-formed span
    passes through unchanged.

    ``resolve_label(namespace, field_path)`` and ``resolve_objectname(namespace)``
    are small caller-supplied lookups (typically backed by live field/object
    metadata) — this module has no fetching of its own. Either may return
    ``None`` to say "I don't know," in which case this module's own
    best-effort fallback applies. `resolve_objectname` is only ever called
    for a namespace outside :data:`RESERVED_NAMESPACES` — the reserved set is
    decided here, not by whether the resolver happens to succeed.
    """
    out: list[str] = []
    last = 0
    for m in _RENDER_RE.finditer(text):
        out.append(html.escape(text[last : m.start()]))
        last = m.end()
        if m.group(1) is None:
            out.append(m.group(0))
            continue
        namespace, _, field_path = m.group(1).partition(".")

        label = resolve_label(namespace, field_path) if resolve_label else None
        if label is None:
            label = _fallback_label(namespace, field_path)

        attrs = [
            f'data-merge-field-fallback-label="{html.escape(label)}"',
            f'data-merge-field-relationship="{namespace}.{field_path}"',
        ]
        if namespace not in RESERVED_NAMESPACES and resolve_objectname is not None:
            objectname = resolve_objectname(namespace)
            if objectname:
                attrs.append(f'data-merge-field-objectname="{html.escape(objectname)}"')

        out.append(
            f'<span class="kzn-merge-field" {" ".join(attrs)}>'
            f"{html.escape(m.group(0))}</span>"
        )
    out.append(html.escape(text[last:]))
    return "".join(out)


_TAG_RE = re.compile(r"<[^>]*>")
_LINE_RE = re.compile(r"\r?\n")


def render_html(
    text: str,
    *,
    resolve_label: ResolveLabel | None = None,
    resolve_objectname: ResolveObjectName | None = None,
) -> str:
    """Plain text as the builder's rich-text editors store it: a ``<p>`` per
    line, an empty line an empty ``<p></p>``, each line through
    :func:`render`."""
    return "".join(
        "<p>"
        + render(
            line, resolve_label=resolve_label, resolve_objectname=resolve_objectname
        )
        + "</p>"
        for line in _LINE_RE.split(text)
    )


def same_text(text: str, html_text: str) -> bool:
    """Whether ``html_text`` says what ``text`` says: tags stripped, entities
    decoded and all whitespace dropped. The builder's plain side drops the
    paragraph breaks its HTML side keeps, so line structure can't count."""
    plain = "".join(text.split())
    return plain == "".join(html.unescape(_TAG_RE.sub("", html_text)).split())
