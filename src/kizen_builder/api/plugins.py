"""Installed plugins and business apps, as the Kizen UI reads them, and the
assets linked to a business app.

Endpoints:
  GET /api/external-integrations/bootstrap
      every install the caller sees, keyed by plugin api_name: ``name``,
      ``version``, ``installed_version``, ``business_config``,
      ``employee_config``, ``routable_pages[]``, ``toolbar_items[]``, ...
  GET /api/external-integrations/plugin-apps/{business_id}/apps
      the business's own apps: ``api_name``, ``base_api_name``,
      ``live_version`` (null until published), ``status``, ``versions[]``
  GET /api/external-integrations/business-plugin-apps
      every install, marketplace and business alike: ``id``, ``source``,
      ``plugin_app.api_name``. Not paginated.
  GET|POST|DELETE /api/external-integrations/business-plugin-apps/{id}/assets
      a business app's linked assets (``{"assets": [...]}``); POST links and
      DELETE unlinks ``{"asset_type", "asset"}``. ``{id}`` is the install id or
      its api_name. DELETE takes the same JSON body as POST.
  GET /api/external-integrations/assets?asset_type=&asset=&related_type=
      the reverse lookup: what an asset is linked to (``{"related": [...]}``).
"""

from __future__ import annotations

from typing import Any

from kizen_builder.api.client import KizenClient

_INSTALLS = "/api/external-integrations/business-plugin-apps"


def get_bootstrap(client: KizenClient) -> dict[str, Any]:
    return client.get("/api/external-integrations/bootstrap")


def list_business_apps(client: KizenClient, business_id: str) -> list[dict[str, Any]]:
    return client.paginate(f"/api/external-integrations/plugin-apps/{business_id}/apps")


def list_business_plugin_apps(client: KizenClient) -> list[dict[str, Any]]:
    return client.get(_INSTALLS) or []


def _assets_path(identifier: str) -> str:
    return f"{_INSTALLS}/{identifier}/assets"


def list_app_assets(
    client: KizenClient, identifier: str, asset_type: str | None = None
) -> list[dict[str, Any]]:
    params = {"asset_type": asset_type} if asset_type else None
    body = client.get(_assets_path(identifier), params=params) or {}
    return body.get("assets") or []


def add_app_asset(
    client: KizenClient, identifier: str, body: dict[str, Any]
) -> dict[str, Any]:
    return client.post(_assets_path(identifier), json=body)


def remove_app_asset(client: KizenClient, identifier: str, body: dict[str, Any]) -> Any:
    return client.delete(_assets_path(identifier), json=body)


def related_assets(
    client: KizenClient,
    asset_type: str,
    asset: str,
    related_type: str | None = None,
) -> list[dict[str, Any]]:
    params = {"asset_type": asset_type, "asset": asset}
    if related_type:
        params["related_type"] = related_type
    body = client.get("/api/external-integrations/assets", params=params) or {}
    return body.get("related") or []
