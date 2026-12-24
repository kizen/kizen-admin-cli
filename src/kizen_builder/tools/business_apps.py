"""Installed plugins and business apps, the automation steps they ship, and
the assets linked to a business app.

Installs are keyed by the bootstrap's api_name, which is what a
``plugin_code_step``'s ``plugin_app_api_name`` takes. `business-apps steps`
also takes a business app's ``base_api_name``; a plugin step doesn't (Kizen
400s it, confirmed live 2026-12-03).

Asset links are read here; linking and unlinking are planned in
``tools/planners/app_assets.py``.
"""

from __future__ import annotations

import difflib
import uuid
from typing import Any

from kizen_builder.api import plugins as plugins_api
from kizen_builder.api.client import KizenAPIError, KizenClient
from kizen_builder.config import load_env_config
from kizen_builder.utils import is_uuid

# CLI asset type → the API's ``asset_type``.
ASSET_TYPES: dict[str, str] = {
    "object": "custom_object",
    "activity": "activity",
    "automation": "agentic_workflow",
    "dashboard": "dashboard",
    "homepage": "homepage",
    "chart-group": "chart_group",
    "form": "form",
    "survey": "survey",
    "smart-connector": "smart_connector",
    "secret": "integration_secret",
    "role": "role",
    "permission-group": "permission_group",
    "filter-group": "filter_group",
    "toolbar-template": "toolbar_template",
    "email-template": "email_template",
    "business-variable": "business_variable",
    "team-member-field": "team_member_field",
}
API_ASSET_TYPES: dict[str, str] = {v: k for k, v in ASSET_TYPES.items()}
# Types with no api_name: the API takes their UUID only.
NAME_ONLY_TYPES = frozenset(
    {"role", "permission-group", "filter-group", "toolbar-template", "email-template"}
)


def cli_asset_type(api_type: str) -> str:
    """The CLI name for an API ``asset_type``; an unknown one shows as itself."""
    return API_ASSET_TYPES.get(api_type, api_type)


def did_you_mean(name: str, choices: list[str]) -> str:
    close = difflib.get_close_matches(name, choices, n=1)
    return f"; did you mean '{close[0]}'?" if close else ""


def _kind(api_name: str, app: dict[str, Any] | None) -> str:
    if app is not None:
        return "business app"
    if "_preview_" in api_name:
        return "plugin preview"
    return "plugin"


def _in_viewer_preview(app: dict[str, Any] | None) -> bool:
    """Bootstrap shows the viewer's own preview of this business app, under
    the live api_name, rather than its published version."""
    current = (app or {}).get("current_version") or {}
    return current.get("status") == "preview" and bool(
        current.get("is_current_for_viewer")
    )


def viewer_previews(apps: list[dict[str, Any]]) -> set[str]:
    return {str(a.get("api_name")) for a in apps if _in_viewer_preview(a)}


def key_for_base(apps: list[dict[str, Any]], base_api_name: str) -> str | None:
    return next(
        (a.get("api_name") for a in apps if a.get("base_api_name") == base_api_name),
        None,
    )


def read_installs() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The bootstrap's installs by api_name, and the business's own apps."""
    config = load_env_config()
    with KizenClient(config) as client:
        bootstrap = plugins_api.get_bootstrap(client) or {}
        apps = plugins_api.list_business_apps(client, config.business_id)
    return bootstrap, apps


def _version(install: dict[str, Any], app: dict[str, Any] | None) -> str:
    if _in_viewer_preview(app):
        return "preview"
    return str(install.get("installed_version") or "")


def install_rows(
    bootstrap: dict[str, Any], apps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_key = {a.get("api_name"): a for a in apps}
    rows = []
    for api_name, install in sorted(bootstrap.items()):
        if not isinstance(install, dict):
            continue
        app = by_key.get(api_name)
        row = {
            "api_name": api_name,
            "name": install.get("name") or "",
            "kind": _kind(api_name, app),
            "version": _version(install, app),
            "steps": len(install.get("automation_action_configs") or []),
        }
        if app is not None:
            row["base_api_name"] = app.get("base_api_name")
            row["status"] = app.get("status")
        rows.append(row)
    # Bootstrap leaves out a business app's preview for a user who doesn't
    # have it in use, and leaves out disabled apps; the apps list has them.
    for key, app in by_key.items():
        if key is None or isinstance(bootstrap.get(key), dict):
            continue
        rows.append(
            {
                "api_name": key,
                "name": app.get("name") or "",
                "kind": "business app",
                "version": str(app.get("live_version") or ""),
                "steps": None,  # unknown: bootstrap is where steps come from
                "base_api_name": app.get("base_api_name"),
                "status": app.get("status"),
            }
        )
    return sorted(rows, key=lambda r: str(r["api_name"]))


def list_installs(with_steps: bool = False, own: bool = False) -> list[dict[str, Any]]:
    """One row per install the caller sees, plugins and business apps alike,
    plus each business app that bootstrap doesn't show. ``own`` keeps only
    the business's own apps."""
    rows = install_rows(*read_installs())
    if own:
        rows = [r for r in rows if r["kind"] == "business app"]
    return [r for r in rows if r["steps"]] if with_steps else rows


def resolve_install(
    ref: str, bootstrap: dict[str, Any], apps: list[dict[str, Any]], env: str
) -> str:
    """The bootstrap key for an install api_name or a business app's
    ``base_api_name``."""
    if isinstance(bootstrap.get(ref), dict):
        return ref
    key = key_for_base(apps, ref)
    if key is not None and isinstance(bootstrap.get(key), dict):
        return str(key)
    hint = did_you_mean(ref, sorted(bootstrap))
    raise LookupError(
        f"no install '{ref}' in '{env}'{hint or '.'} Run kizen business-apps list."
    )


def _app_row(ref: str, apps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The business app ``ref`` names, by api_name, then by base_api_name."""
    return next((a for a in apps if a.get("api_name") == ref), None) or next(
        (a for a in apps if a.get("base_api_name") == ref), None
    )


def _hidden_app_message(ref: str, status: Any) -> str:
    """Why `steps` can't show a business app that bootstrap leaves out."""
    if status == "disabled":
        return f"'{ref}' is disabled; its steps aren't available."
    if status == "preview":
        return (
            f"'{ref}' is a business app whose steps aren't visible to this user: "
            "its preview isn't in use for them."
        )
    return (
        f"'{ref}' is a business app that isn't among this user's installs; "
        "its steps aren't available."
    )


def _param(p: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: p.get(k) for k in ("name", "label", "data_type", "required", *keys)}


def step_row(step: dict[str, Any]) -> dict[str, Any]:
    return {
        "action_step_api_name": step.get("action_step_api_name"),
        "name": step.get("name"),
        "inputs": [_param(p, "is_list", "options") for p in step.get("inputs") or []],
        "outputs": [_param(p, "is_list") for p in step.get("outputs") or []],
        "secrets": step.get("secrets") or [],
    }


def spec_block(api_name: str, step: dict[str, Any]) -> dict[str, Any]:
    """An ``action_plugin_code_step`` that binds every required input and
    output to a placeholder."""
    return {
        "plugin_app_api_name": api_name,
        "action_step_api_name": step.get("action_step_api_name"),
        "inputs": [
            {
                "name": p["name"],
                "input_type": "static_value",
                "static_value": "<value>",
                **({"is_list": True} if p.get("is_list") else {}),
            }
            for p in step.get("inputs") or []
            if p.get("required")
        ],
        "outputs": [
            {
                "name": p["name"],
                "output_type": "variable",
                "variable_name": "<variable name>",
                **({"is_list": True} if p.get("is_list") else {}),
            }
            for p in step.get("outputs") or []
            if p.get("required")
        ],
    }


def list_steps(ref: str, step_name: str | None = None) -> dict[str, Any]:
    """One install's steps, or one step's detail and a spec block for it. The
    step's script is left out."""
    config = load_env_config()
    with KizenClient(config) as client:
        bootstrap = plugins_api.get_bootstrap(client) or {}
        apps = (
            []
            if isinstance(bootstrap.get(ref), dict)
            else plugins_api.list_business_apps(client, config.business_id)
        )
    try:
        api_name = resolve_install(ref, bootstrap, apps, config.name)
    except LookupError:
        hidden = _app_row(ref, apps)
        if hidden is not None:
            raise LookupError(_hidden_app_message(ref, hidden.get("status"))) from None
        raise
    steps = bootstrap[api_name].get("automation_action_configs") or []
    result: dict[str, Any] = {"api_name": api_name}
    if step_name is None:
        result["steps"] = [step_row(s) for s in steps]
        return result
    step = next((s for s in steps if s.get("action_step_api_name") == step_name), None)
    if step is None:
        names = [str(s.get("action_step_api_name")) for s in steps]
        hint = did_you_mean(step_name, names)
        raise LookupError(
            f"'{api_name}' ships no step '{step_name}'"
            + (hint or f". Its steps: {', '.join(names) or '(none)'}")
        )
    result["step"] = {k: v for k, v in step.items() if k != "script"}
    result["spec_block"] = spec_block(api_name, step)
    return result


# --- business-app assets ---------------------------------------------------


def _same_uuid(a: Any, b: Any) -> bool:
    try:
        return uuid.UUID(str(a)) == uuid.UUID(str(b))
    except ValueError:
        return False


def _candidates(
    installs: list[dict[str, Any]], apps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every install, merged with its apps-list row, plus each apps-list row
    with no install (``id`` None)."""
    by_api = {a.get("api_name"): a for a in apps}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i in installs:
        api_name = str((i.get("plugin_app") or {}).get("api_name") or "")
        app = by_api.get(api_name) or {}
        seen.add(api_name)
        out.append(
            {
                "id": i.get("id"),
                "api_name": api_name,
                "base_api_name": app.get("base_api_name"),
                "name": app.get("name") or (i.get("plugin_app") or {}).get("name"),
                "status": app.get("status"),
                "source": i.get("source"),
            }
        )
    for key, app in by_api.items():
        if key is None or key in seen:
            continue
        out.append(
            {
                "id": None,
                "api_name": key,
                "base_api_name": app.get("base_api_name"),
                "name": app.get("name"),
                "status": app.get("status"),
                "source": "business",
            }
        )
    return out


def resolve_business_app(
    client: KizenClient, business_id: str, ref: str
) -> dict[str, Any]:
    """The business app ``ref`` names: an install UUID, an installed api_name
    or a ``base_api_name``. Returns its install ``id``, ``api_name``,
    ``base_api_name``, ``name`` and ``status``.

    Raises ``LookupError`` for a miss, a ref that matches more than one app
    (one app's installed api_name can equal another's base name), a
    marketplace install, or an app with no install this user can see.
    """
    candidates = _candidates(
        plugins_api.list_business_plugin_apps(client),
        plugins_api.list_business_apps(client, business_id),
    )
    if is_uuid(ref):
        matches = [c for c in candidates if c["id"] and _same_uuid(c["id"], ref)]
    else:
        matches = [c for c in candidates if ref in (c["api_name"], c["base_api_name"])]
    if not matches:
        names = sorted(
            {
                str(n)
                for c in candidates
                if c["source"] == "business"
                for n in (c["api_name"], c["base_api_name"])
                if n
            }
        )
        hint = did_you_mean(ref, names)
        raise LookupError(
            f"no business app '{ref}'{hint or '.'} Run kizen business-apps list --own."
        )
    if len(matches) > 1:
        named = ", ".join(
            f"{c['api_name']} ({c['id'] or 'no install'})" for c in matches
        )
        raise LookupError(
            f"'{ref}' matches more than one app: {named}. Use the install UUID."
        )
    (app,) = matches
    if app["source"] != "business":
        raise LookupError(
            f"'{ref}' is a marketplace install; only business apps can have assets."
        )
    if app["id"] is None:
        raise LookupError(
            f"'{ref}' is a business app with no install this user can see; "
            "its assets can't be read or changed."
        )
    return {k: app[k] for k in ("id", "api_name", "base_api_name", "name", "status")}


def not_found_detail(e: KizenAPIError) -> str:
    from kizen_builder.tools.references import api_error_detail

    return api_error_detail(e)


def read_app_links(
    client: KizenClient, app_id: str, asset_type: str | None = None
) -> list[dict[str, Any]]:
    """The app's links as the API returns them (``RelatedAsset`` rows)."""
    return plugins_api.list_app_assets(client, app_id, asset_type)


def link_row(link: dict[str, Any]) -> dict[str, Any]:
    row = {
        "type": cli_asset_type(str(link.get("asset_type"))),
        "name": link.get("name"),
        "api_name": link.get("api_name"),
        "origin": link.get("origin"),
        "id": link.get("id"),
    }
    if link.get("custom_object_id"):
        row["object_id"] = link["custom_object_id"]
    return row


def list_assets(app_ref: str, cli_type: str | None = None) -> dict[str, Any]:
    """The assets linked to one business app, as display rows."""
    config = load_env_config()
    with KizenClient(config) as client:
        app = resolve_business_app(client, config.business_id, app_ref)
        api_type = ASSET_TYPES[cli_type] if cli_type else None
        try:
            links = read_app_links(client, app["id"], api_type)
        except KizenAPIError as e:
            if e.status_code != 404:
                raise
            raise LookupError(
                f"business app '{app_ref}' not found: {not_found_detail(e)}"
            ) from e
    return {"app": app["api_name"], "assets": [link_row(link) for link in links]}


class AssetResolver:
    """Turns an asset ref into what to send as ``asset``, reading each list it
    needs once and reusing it for later refs.

    A UUID is sent in canonical form. A type with an api_name sends it
    unchanged; the server resolves it. A name-only type resolves its name to
    a UUID from its list. Raises ``LookupError`` or ``ValueError`` when a
    name doesn't resolve.
    """

    def __init__(self, client: KizenClient) -> None:
        self._client = client
        self._lists: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def _list(self, kind: str, scope: str = "") -> list[dict[str, Any]]:
        key = (kind, scope)
        if key not in self._lists:
            self._lists[key] = self._fetch(kind, scope)
        return self._lists[key]

    def _fetch(self, kind: str, scope: str) -> list[dict[str, Any]]:
        from kizen_builder.api import messages as messages_api
        from kizen_builder.api import permissions as perm_api
        from kizen_builder.api import saved_views as sv_api
        from kizen_builder.api import toolbar_templates as tt_api

        c = self._client
        if kind == "role":
            return perm_api.list_roles(c)
        if kind == "permission-group":
            return perm_api.list_permission_groups(c)
        if kind == "toolbar-template":
            return tt_api.list_toolbar_templates(c)
        if kind == "email-template":
            return messages_api.list_templates(c)
        from kizen_builder.tools.saved_views import resolve_object_id

        return sv_api.list_saved_views(
            c, resolve_object_id(scope), sv_api.FILTER_GROUPS_BASE
        )

    def resolve(
        self, cli_type: str, asset: str, object_api_name: str | None = None
    ) -> tuple[str, str | None]:
        """What to send as ``asset``, and the asset's UUID when it is known."""
        if is_uuid(asset):
            canonical = str(uuid.UUID(asset))
            return canonical, canonical
        if cli_type not in NAME_ONLY_TYPES:
            return asset, None
        from kizen_builder.tools.messages import match_template
        from kizen_builder.tools.permissions import resolve_by_name
        from kizen_builder.tools.saved_views import match_saved_view
        from kizen_builder.tools.toolbar_templates import match_toolbar_template

        if cli_type == "role":
            found = resolve_by_name(asset, self._list("role"), "role")
        elif cli_type == "permission-group":
            found = resolve_by_name(
                asset, self._list("permission-group"), "permission group"
            )
        elif cli_type == "filter-group":
            if not object_api_name:
                raise ValueError(
                    f"filter-group '{asset}' is a name; give its object (--object, "
                    "or `object` in the spec), or use its UUID."
                )
            found = match_saved_view(
                self._list("filter-group", object_api_name), asset, object_api_name
            )
        elif cli_type == "toolbar-template":
            found = match_toolbar_template(asset, self._list("toolbar-template"))
        else:  # email-template
            found = match_template(asset, self._list("email-template"))
        return str(found["id"]), str(found["id"])


def apps_for(
    cli_type: str, asset: str, object_api_name: str | None = None
) -> list[dict[str, Any]]:
    """The business apps an asset is linked to."""
    config = load_env_config()
    with KizenClient(config) as client:
        value, _ = AssetResolver(client).resolve(cli_type, asset, object_api_name)
        try:
            related = plugins_api.related_assets(
                client,
                ASSET_TYPES[cli_type],
                value,
                related_type="business_plugin_app",
            )
        except KizenAPIError as e:
            if e.status_code != 404:
                raise
            raise LookupError(
                f"{cli_type} '{asset}' not found: {not_found_detail(e)}"
            ) from e
    return [
        {
            "name": r.get("name"),
            "api_name": r.get("api_name"),
            "origin": r.get("origin"),
            "id": r.get("id"),
        }
        for r in related
    ]
