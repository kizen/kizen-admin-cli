"""`kizen business-apps` — installed plugins and business apps, the
automation steps they ship, and the assets linked to a business app."""

from __future__ import annotations

from typing import Any

import typer
from rich.table import Table
from rich.text import Text

from kizen_builder import output as out
from kizen_builder.cli._mutations import _read_spec, _run_mutation
from kizen_builder.cli._shared import (
    FULL_OPTION,
    JSON_OPTION,
    MUTATION_JSON_OPTION,
    OUTPUT_OPTION,
    app,
    cli_errors,
    console,
    err_console,
)
from kizen_builder.tools import business_apps as ba_tools
from kizen_builder.tools.planners import app_assets as asset_planner
from kizen_builder.utils import is_uuid

EPILOG = "See `kizen docs show business-apps`"

business_apps_app = typer.Typer(
    help="List installed plugins and business apps and the steps they ship; "
    "list, link and unlink a business app's assets.",
    no_args_is_help=True,
)
app.add_typer(business_apps_app, name="business-apps")


@business_apps_app.command("list", epilog=EPILOG)
def business_apps_list(
    with_steps: bool = typer.Option(
        False, "--with-steps", help="Only installs that ship automation steps."
    ),
    own: bool = typer.Option(False, "--own", help="Only the business's own apps."),
    output: str = OUTPUT_OPTION,
    json_out: bool = JSON_OPTION,
) -> None:
    """List every plugin and business app installed in the configured env.

    `api_name` is what a plugin_code_step's plugin_app_api_name takes; `kizen
    business-apps steps <api_name>` lists its steps. A business app this user
    can't see in use (another developer's preview, or a disabled app) is
    listed with an unknown step count: null in JSON, blank in CSV and tables.
    Check that a JSON count is an integer before doing arithmetic.
    """
    fmt = out.resolve_format(output, json_out)
    with cli_errors():
        rows = ba_tools.list_installs(with_steps=with_steps, own=own)
    columns = [
        out.Column("api_name", "api_name"),
        out.Column("name", "name"),
        out.Column("kind", "kind"),
        out.Column("version", "version"),
        out.Column("steps", "steps"),
        out.Column("base_api_name", "base_api_name"),
        out.Column("status", "status"),
    ]

    def table() -> None:
        t = Table(title="Installed plugins and business apps")
        t.add_column("api_name")
        t.add_column("name")
        t.add_column("kind")
        t.add_column("version")
        t.add_column("steps", justify="right")
        t.add_column("base_api_name")
        t.add_column("status")
        for r in rows:
            t.add_row(
                Text(r["api_name"]),
                Text(r["name"]),
                r["kind"],
                Text(r["version"]),
                out.cell_str(r["steps"]),
                Text(out.cell_str(r.get("base_api_name"))),
                Text(out.cell_str(r.get("status"))),
            )
        console.print(t)

    out.render(
        fmt,
        json_data=rows,
        table=table,
        csv_rows=rows,
        csv_columns=columns,
        prune=False,
    )


def _names(params: list[dict[str, Any]]) -> str:
    return ", ".join(p["name"] + ("*" if p.get("required") else "") for p in params)


def _options(p: dict[str, Any]) -> str:
    opts = p.get("options") or []
    return ", ".join(str(o.get("value", o) if isinstance(o, dict) else o) for o in opts)


@business_apps_app.command("steps", epilog=EPILOG)
def business_apps_steps(
    api_name: str = typer.Argument(
        ..., help="Install api_name, or a business app's base_api_name."
    ),
    step: str | None = typer.Argument(
        None,
        help="One step's action_step_api_name: its inputs, outputs and a spec block.",
    ),
    output: str = OUTPUT_OPTION,
    json_out: bool = JSON_OPTION,
) -> None:
    """List the automation steps an install ships, with their inputs and
    outputs (* marks required).

    With a step, show its inputs and outputs in full and print an
    action_plugin_code_step block that binds every required one.
    """
    fmt = out.resolve_format(output, json_out)
    with cli_errors(LookupError):
        result = ba_tools.list_steps(api_name, step)

    if step is None:
        rows = result["steps"]
        columns = [
            out.Column("action_step_api_name", "action_step_api_name"),
            out.Column("name", "name"),
            out.Column("inputs", lambda r: _names(r["inputs"])),
            out.Column("outputs", lambda r: _names(r["outputs"])),
        ]

        def steps_table() -> None:
            t = Table(title=f"Steps in {result['api_name']}")
            t.add_column("action_step_api_name")
            t.add_column("name")
            t.add_column("inputs (* required)")
            t.add_column("outputs")
            for r in rows:
                t.add_row(
                    Text(str(r["action_step_api_name"])),
                    Text(r["name"] or ""),
                    Text(_names(r["inputs"])),
                    Text(_names(r["outputs"])),
                )
            console.print(t)

        out.render(
            fmt, json_data=result, table=steps_table, csv_rows=rows, csv_columns=columns
        )
        return

    detail = result["step"]

    def detail_table() -> None:
        console.print(
            Text(
                f"{detail['action_step_api_name']} — {detail['name'] or ''}",
                style="bold",
            )
        )
        description = detail.get("action_description") or detail.get(
            "overall_description"
        )
        if description:
            console.print(description, markup=False, emoji=False, soft_wrap=True)
        for side, cols in (
            (
                "inputs",
                ("name", "label", "data_type", "required", "is_list", "options"),
            ),
            ("outputs", ("name", "label", "data_type", "required", "is_list")),
        ):
            t = Table(title=side)
            for c in cols:
                t.add_column(c)
            for p in detail.get(side) or []:
                t.add_row(
                    *(
                        Text(_options(p) if c == "options" else out.cell_str(p.get(c)))
                        for c in cols
                    )
                )
            console.print(t)
        if detail.get("secrets"):
            console.print(
                Text(f"secrets: {', '.join(str(s) for s in detail['secrets'])}")
            )
        console.print("action_plugin_code_step:", style="bold")
        console.print(
            out.dumps_json(result["spec_block"]),
            markup=False,
            emoji=False,
            soft_wrap=True,
        )

    out.render(fmt, json_data=result, table=detail_table, prune=False)


# --- assets ----------------------------------------------------------------

_TYPES_HELP = ", ".join(ba_tools.ASSET_TYPES)
_DRY_RUN = typer.Option(False, "--dry-run", help="Show the plan without applying.")
_YES = typer.Option(False, "--yes", "-y", help="Skip the y/N confirmation prompt.")
_OBJECT = typer.Option(
    None,
    "--object",
    help="The object a filter-group given by name belongs to (its api_name).",
)


def _check_type(cli_type: str) -> None:
    if cli_type not in ba_tools.ASSET_TYPES:
        hint = ba_tools.did_you_mean(cli_type, list(ba_tools.ASSET_TYPES))
        raise typer.BadParameter(
            f"unknown asset type '{cli_type}'{hint or '.'} Types: {_TYPES_HELP}."
        )


@business_apps_app.command("assets", epilog=EPILOG)
def business_apps_assets(
    app_ref: str = typer.Argument(
        ...,
        metavar="APP",
        help="A business app: its api_name, base_api_name or install UUID.",
    ),
    asset_type: str | None = typer.Option(
        None, "--type", "-t", help=f"Only this asset type: {_TYPES_HELP}."
    ),
    output: str = OUTPUT_OPTION,
    json_out: bool = JSON_OPTION,
) -> None:
    """List the assets linked to a business app, with each link's origin.

    `automatic` links come from what the app uses, `import` from a
    configuration import, and `manual` from `kizen business-apps link`.
    """
    if asset_type is not None:
        _check_type(asset_type)
    fmt = out.resolve_format(output, json_out)
    with cli_errors(LookupError):
        result = ba_tools.list_assets(app_ref, asset_type)
    rows = result["assets"]
    columns = [
        out.Column("type", "type"),
        out.Column("name", "name"),
        out.Column("api_name", "api_name"),
        out.Column("origin", "origin"),
        out.Column("id", "id"),
        out.Column("object_id", "object_id"),
    ]

    def table() -> None:
        t = Table(title=f"Assets linked to {result['app']}")
        for c in ("type", "name", "api_name", "origin"):
            t.add_column(c)
        t.add_column("id", style="dim")
        for r in rows:
            t.add_row(
                Text(r["type"]),
                Text(out.cell_str(r.get("name"))),
                Text(out.cell_str(r.get("api_name"))),
                Text(out.cell_str(r.get("origin"))),
                Text(out.cell_str(r.get("id"))),
            )
        console.print(t)
        if not rows:
            console.print("[dim]No linked assets.[/dim]")

    out.render(fmt, json_data=rows, table=table, csv_rows=rows, csv_columns=columns)


def _link_command(
    action: str,
    app_ref: str,
    asset_type: str | None,
    asset: str | None,
    object_api_name: str | None,
    spec_file: str,
    dry_run: bool,
    yes: bool,
    json_out: bool,
    full: bool,
) -> None:
    if asset_type is not None and spec_file:
        err_console.print(
            "[red]error:[/red] pass either TYPE ASSET or a spec "
            "(--spec-file/stdin), not both."
        )
        raise typer.Exit(code=2)
    if asset_type is not None and asset is None:
        err_console.print("[red]error:[/red] TYPE needs an ASSET after it.")
        raise typer.Exit(code=2)
    if asset_type is not None:
        _check_type(asset_type)
    if asset_type is None and object_api_name is not None:
        err_console.print(
            "[red]error:[/red] --object goes with TYPE ASSET; in a spec, give "
            "`object` on the asset."
        )
        raise typer.Exit(code=2)
    if asset_type is not None:
        ref: dict[str, str] = {"type": asset_type, "asset": str(asset)}
        if object_api_name is not None:
            ref["object"] = object_api_name
        refs: object = [ref]
        from_stdin = False
    else:
        refs, from_stdin = _read_spec(spec_file, "asset")
    _run_mutation(
        lambda: asset_planner.plan_app_assets(app_ref, refs, action),  # type: ignore[arg-type]
        dry_run=dry_run,
        yes=yes,
        json_out=json_out,
        full=full,
        stdin_consumed=from_stdin,
    )


_APP_ARG = typer.Argument(
    ...,
    metavar="APP",
    help="A business app: its api_name, base_api_name or install UUID.",
)
_TYPE_ARG = typer.Argument(None, metavar="[TYPE]", help=f"Asset type: {_TYPES_HELP}.")
_ASSET_ARG = typer.Argument(
    None,
    metavar="[ASSET]",
    help="The asset's api_name or UUID; a name for a role, permission-group, "
    "filter-group, toolbar-template or email-template.",
)
_SPEC_FILE = typer.Option(
    "",
    "--spec-file",
    help='A JSON list of assets: [{"type": ..., "asset": ..., "object": ...}]. '
    "Reads stdin when neither this nor TYPE ASSET is given.",
)


@business_apps_app.command("link", epilog=EPILOG)
def business_apps_link(
    app_ref: str = _APP_ARG,
    asset_type: str | None = _TYPE_ARG,
    asset: str | None = _ASSET_ARG,
    object_api_name: str | None = _OBJECT,
    spec_file: str = _SPEC_FILE,
    dry_run: bool = _DRY_RUN,
    yes: bool = _YES,
    json_out: bool = MUTATION_JSON_OPTION,
    full: bool = FULL_OPTION,
) -> None:
    """Link one asset (TYPE ASSET) or a list of them (a spec) to a business app.

    The whole list is one plan with one confirmation. An asset that is already
    linked is skipped, which keeps an automatic or import link from turning
    manual.
    """
    _link_command(
        "link",
        app_ref,
        asset_type,
        asset,
        object_api_name,
        spec_file,
        dry_run,
        yes,
        json_out,
        full,
    )


@business_apps_app.command("unlink", epilog=EPILOG)
def business_apps_unlink(
    app_ref: str = _APP_ARG,
    asset_type: str | None = _TYPE_ARG,
    asset: str | None = _ASSET_ARG,
    object_api_name: str | None = _OBJECT,
    spec_file: str = _SPEC_FILE,
    dry_run: bool = _DRY_RUN,
    yes: bool = _YES,
    json_out: bool = MUTATION_JSON_OPTION,
    full: bool = FULL_OPTION,
) -> None:
    """Unlink one asset (TYPE ASSET) or a list of them (a spec) from a business
    app.

    An asset that isn't linked is skipped. While the app still uses an asset,
    Kizen re-creates its link as automatic; the plan warns when that can
    happen.
    """
    _link_command(
        "unlink",
        app_ref,
        asset_type,
        asset,
        object_api_name,
        spec_file,
        dry_run,
        yes,
        json_out,
        full,
    )


@business_apps_app.command("for", epilog=EPILOG)
def business_apps_for(
    asset_type: str = typer.Argument(
        ..., metavar="TYPE", help=f"Asset type: {_TYPES_HELP}."
    ),
    asset: str = typer.Argument(
        ...,
        metavar="ASSET",
        help="The asset's api_name or UUID; a name for a role, permission-group, "
        "filter-group, toolbar-template or email-template.",
    ),
    object_api_name: str | None = _OBJECT,
    output: str = OUTPUT_OPTION,
    json_out: bool = JSON_OPTION,
) -> None:
    """List the business apps an asset is linked to, with each link's origin."""
    _check_type(asset_type)
    if asset_type == "filter-group" and not is_uuid(asset) and not object_api_name:
        raise typer.BadParameter(
            "a filter-group given by name needs --object (its object's api_name)."
        )
    fmt = out.resolve_format(output, json_out)
    with cli_errors(LookupError, ValueError):
        rows = ba_tools.apps_for(asset_type, asset, object_api_name)
    columns = [
        out.Column("name", "name"),
        out.Column("api_name", "api_name"),
        out.Column("origin", "origin"),
    ]

    def table() -> None:
        t = Table(title=f"Business apps linked to {asset_type} {asset}")
        for c in ("name", "api_name", "origin"):
            t.add_column(c)
        for r in rows:
            t.add_row(
                Text(out.cell_str(r.get("name"))),
                Text(out.cell_str(r.get("api_name"))),
                Text(out.cell_str(r.get("origin"))),
            )
        console.print(t)
        if not rows:
            console.print("[dim]No business app links this asset.[/dim]")

    out.render(fmt, json_data=rows, table=table, csv_rows=rows, csv_columns=columns)
