"""Where-used lookups against the Kizen API (``/api/references/…``, plus
``/api/activities/{id}/references``).

Each endpoint answers "what in Kizen uses this?" with the same loose shape:
integer counts, plus lists of the automations, forms, dashboards and so on
that name the target. ``tools/references.py`` reads them all the same way.
"""

from __future__ import annotations

from typing import Any, Literal

from kizen_builder.api.client import KizenClient


def object_references(client: KizenClient, object_id: str) -> dict[str, Any]:
    """GET /api/references/custom-objects/{object_id}/.

    The trailing slash is required, unlike on every other endpoint here:
    without it, or with an api_name, Kizen answers an HTML 404. An unknown
    UUID gets a JSON 404.
    """
    return client.get(f"/api/references/custom-objects/{object_id}/")


def form_references(
    client: KizenClient, form_id: str, kind: Literal["form", "survey"]
) -> dict[str, Any]:
    """GET /api/references/forms/{form_id}, or /surveys/{form_id}.

    UUID only: an api_name gets an HTML 404, an unknown UUID a JSON 404.
    """
    return client.get(f"/api/references/{kind}s/{form_id}")


def field_references(
    client: KizenClient, object_id: str, field_id: str
) -> dict[str, Any]:
    """GET /api/references/custom-objects/{object_id}/fields/{field_id}.

    Both ids are UUIDs; an api_name in either place gets an HTML 404.
    """
    return client.get(f"/api/references/custom-objects/{object_id}/fields/{field_id}")


def role_references(client: KizenClient, role_id: str) -> dict[str, Any]:
    """GET /api/references/roles/{role_id}. An unknown UUID gets a JSON 404."""
    return client.get(f"/api/references/roles/{role_id}")


def permission_group_references(client: KizenClient, group_id: str) -> dict[str, Any]:
    """GET /api/references/permission-groups/{group_id}. An unknown UUID gets a
    JSON 404."""
    return client.get(f"/api/references/permission-groups/{group_id}")


def automation_references(client: KizenClient, automation_id: str) -> dict[str, Any]:
    """GET /api/references/automations/{automation_id}. The path takes the
    api_name too; an unknown one gets a JSON 404."""
    return client.get(f"/api/references/automations/{automation_id}")


def activity_references(client: KizenClient, activity_id: str) -> dict[str, Any]:
    """GET /api/activities/{activity_id}/references. The path takes the
    api_name too; an unknown one gets a JSON 404."""
    return client.get(f"/api/activities/{activity_id}/references")
