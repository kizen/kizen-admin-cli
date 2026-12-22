"""`kizen business-apps` — installed plugins and business apps, and the
automation steps they ship."""

from __future__ import annotations

from typing import Any

import typer
from rich.table import Table
from rich.text import Text

from kizen_builder import output as out
from kizen_builder.cli._shared import (
    JSON_OPTION,
    OUTPUT_OPTION,
    app,
    cli_errors,
    console,
)
from kizen_builder.tools import business_apps as ba_tools

EPILOG = "See `kizen docs show business-apps`"

business_apps_app = typer.Typer(
    help="List installed plugins and business apps and the steps they ship.",
    no_args_is_help=True,
)
app.add_typer(business_apps_app, name="business-apps")


@business_apps_app.command("list", epilog=EPILOG)
def business_apps_list(
    with_steps: bool = typer.Option(
        False, "--with-steps", help="Only installs that ship automation steps."
    ),
    output: str = OUTPUT_OPTION,
    json_out: bool = JSON_OPTION,
) -> None:
    """List every plugin and business app installed in the configured env.

    `api_name` is what a plugin_code_step's plugin_app_api_name takes; `kizen
    business-apps steps <api_name>` lists its steps.
    """
    fmt = out.resolve_format(output, json_out)
    with cli_errors():
        rows = ba_tools.list_installs(with_steps=with_steps)
    columns = [
        out.Column("api_name", "api_name"),
        out.Column("name", "name"),
        out.Column("kind", "kind"),
        out.Column("version", "version"),
        out.Column("steps", "steps"),
    ]

    def table() -> None:
        t = Table(title="Installed plugins and business apps")
        t.add_column("api_name")
        t.add_column("name")
        t.add_column("kind")
        t.add_column("version")
        t.add_column("steps", justify="right")
        for r in rows:
            t.add_row(
                Text(r["api_name"]),
                Text(r["name"]),
                r["kind"],
                Text(r["version"]),
                str(r["steps"]),
            )
        console.print(t)

    out.render(fmt, json_data=rows, table=table, csv_rows=rows, csv_columns=columns)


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
