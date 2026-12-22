"""Read tools for installed plugins and business apps, and the automation steps
they ship.

Installs are keyed by the bootstrap's api_name, which is what a
``plugin_code_step``'s ``plugin_app_api_name`` takes. `business-apps steps`
also takes a business app's ``base_api_name``; a plugin step doesn't (Kizen
400s it, confirmed live 2026-12-03).
"""

from __future__ import annotations

import difflib
from typing import Any

from kizen_builder.api import plugins as plugins_api
from kizen_builder.api.client import KizenClient
from kizen_builder.config import load_env_config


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
        rows.append(row)
    return rows


def list_installs(with_steps: bool = False) -> list[dict[str, Any]]:
    """One row per install the caller sees, plugins and business apps alike."""
    rows = install_rows(*read_installs())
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
    api_name = resolve_install(ref, bootstrap, apps, config.name)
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
