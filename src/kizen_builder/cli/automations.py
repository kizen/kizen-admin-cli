"""`kizen automations` — reads (list/get/show), `roundtrip`, `start`, and the
modification/failure diagnostics. Mutations live in `automations_write`.
"""

from __future__ import annotations

import json
import time
from typing import Any

import typer
from pydantic import ValidationError
from rich.markup import escape
from rich.table import Table

from kizen_builder import output as out
from kizen_builder.api.client import KizenAPIError
from kizen_builder.cli._mutations import _confirm_or_abort, _read_spec
from kizen_builder.cli._run_render import (
    history_duration,
    print_step_log,
    print_wait_outcome,
    status_note,
    wait_exit_code,
)
from kizen_builder.cli._shared import (
    JSON_OPTION,
    OUTPUT_OPTION,
    app,
    cli_errors,
    console,
    err_console,
    exit_spec_errors,
)
from kizen_builder.config import load_env_config
from kizen_builder.tools import automations as auto_tools
from kizen_builder.tools import steps as step_tools
from kizen_builder.tools.automation_check import ELIDED
from kizen_builder.tools.planners import automations as auto_planners
from kizen_builder.tools.plans import PlanError

autos_app = typer.Typer(
    help=(
        "Read, create, update, and run automations. Writing a spec? "
        "`step-types show <type>` prints a step's config block, its choices "
        "and a step to start from, with no live env."
    ),
    no_args_is_help=True,
)
app.add_typer(autos_app, name="automations")


def print_warnings(result: dict[str, Any]) -> None:
    """A result's `warnings`, on stderr so `--json` stdout stays parseable."""
    for w in result.get("warnings") or []:
        err_console.print(f"[yellow]warning:[/yellow] {escape(w)}", emoji=False)


@autos_app.command("list")
def autos_list(
    folder: str = typer.Option(
        "", "--folder", help="Filter to one folder, by name or UUID."
    ),
    output: str = OUTPUT_OPTION,
    json_out: bool = JSON_OPTION,
) -> None:
    """List automations in the configured env."""
    fmt = out.resolve_format(output, json_out)
    with cli_errors(PlanError):
        items = auto_tools.list_automations(folder=folder or None)

    def table() -> None:
        t = Table(title="Automations")
        t.add_column("api_name")
        t.add_column("name")
        t.add_column("type")
        t.add_column("active", justify="center")
        t.add_column("rev", justify="right")
        t.add_column("for", style="dim")
        t.add_column("folder", style="dim")
        for a in items:
            t.add_row(
                a["api_name"] or "",
                a["name"] or "",
                a["type"] or "",
                "✓" if a["active"] else "·",
                str(a["revision"]) if a["revision"] is not None else "",
                a["custom_object_name"] or "",
                a["folder_name"] or "",
            )
        console.print(t)

    out.render(
        fmt,
        json_data=items,
        table=table,
        csv_rows=items,
        csv_columns=[
            out.Column("api_name", "api_name"),
            out.Column("name", "name"),
            out.Column("type", "type"),
            out.Column("active", "active"),
            out.Column("revision", "revision"),
            out.Column("custom_object_name", "custom_object_name"),
            out.Column("folder_name", "folder_name"),
            out.Column("folder_id", "folder_id"),
        ],
    )


@autos_app.command("get")
def autos_get(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    output: str = OUTPUT_OPTION,
    json_out: bool = typer.Option(
        False,
        "--json",
        help=(
            "Alias for --output json: top-level fields, an outline of every "
            "trigger and step, then each one with its config block. Strings "
            "over 2,000 characters and filter-rule view_models print as "
            "'<N chars elided; kizen automations steps get <api_name> <key>>', "
            "and so do whole blocks, then whole steps, when the read would "
            "pass 20,000 characters."
        ),
    ),
    raw_out: bool = typer.Option(
        False, "--raw", help="Emit full Kizen API response as JSON."
    ),
) -> None:
    """Show one automation in full (triggers + steps).

    Step rows lead with the key the `steps` verbs take (`s07_condition`).
    `--output json` / `--json` emit the outline first and the config blocks
    after it, one trigger or step per line, so a reader that truncates loses
    configs rather than keys; `--raw` emits the full API response; `--output
    csv` emits the step list (one row per step).
    """
    fmt = out.resolve_format(output, json_out)
    if raw_out:
        with cli_errors(LookupError):
            raw = auto_tools.get_automation(api_name)["raw"]
        out.emit_json(raw)
        return

    with cli_errors(LookupError, PlanError):
        try:
            result = auto_tools.show_automation(api_name)
        except auto_tools.UntranslatedAutomation as e:
            err_console.print(
                f"[yellow]warning:[/yellow] the CLI couldn't translate this "
                f"automation ({escape(str(e))}), so this is the summary: no "
                "step keys or configs. --raw prints the whole API response.",
                emoji=False,
            )
            _print_summary(e.summary, fmt)
            return
    print_warnings(result)
    payload = result["payload"]
    # A spec trigger takes no `key` (the model refuses one), so a trigger
    # copied from here into a spec mustn't carry it.
    triggers = [
        {k: v for k, v in t.items() if k not in ("key", "prefix")}
        for t in payload["triggers"]
    ]
    steps = payload["steps"]

    def table() -> None:
        console.print(
            f"[bold]{escape(result['name'] or '')}[/bold]  "
            f"[dim]({result['api_name']}, id={result['id']}, "
            f"rev={result['revision']})[/dim]"
        )

        trig_table = Table(title="Triggers")
        trig_table.add_column("ord", justify="right")
        trig_table.add_column("type")
        trig_table.add_column("description")
        trig_table.add_column("auth")
        for t in triggers:
            trig_table.add_row(
                str(t["order"]),
                t["type"],
                t.get("description") or "",
                (t.get("trigger_webhook") or {}).get("auth_type") or "",
            )
        console.print(trig_table)

        step_table = Table(title="Steps")
        step_table.add_column("key")
        step_table.add_column("type")
        step_table.add_column("description")
        step_table.add_column("parent", style="dim")
        step_table.add_column("branch")
        for s in steps:
            step_table.add_row(
                s["key"],
                s["type"],
                s.get("description") or "",
                s.get("parent_key") or "",
                s.get("parent_condition") or "",
            )
        console.print(step_table)

    if fmt is out.OutputFormat.JSON:
        typer.echo(out.entry_per_line(_get_json(result, triggers, steps)))
        return
    out.render(
        fmt,
        json_data=None,
        table=table,
        csv_rows=steps,
        csv_columns=[
            out.Column("key", "key"),
            out.Column("type", "type"),
            out.Column("description", "description"),
            out.Column("parent_key", "parent_key"),
            out.Column("parent_condition", "parent_condition"),
        ],
    )


def _print_summary(result: dict[str, Any], fmt: out.OutputFormat) -> None:
    """`get` for an automation the translator can't read: the raw GET's
    triggers and steps, by id."""

    def table() -> None:
        console.print(
            f"[bold]{escape(result['name'] or '')}[/bold]  "
            f"[dim]({result['api_name']}, id={result['id']}, "
            f"rev={result['revision']})[/dim]"
        )
        trig_table = Table(title="Triggers")
        trig_table.add_column("type")
        trig_table.add_column("description")
        trig_table.add_column("auth")
        for t in result["triggers"]:
            trig_table.add_row(
                t["trigger_type"] or "",
                t["description"] or "",
                t.get("auth_type") or "",
            )
        console.print(trig_table)
        step_table = Table(title="Steps")
        step_table.add_column("ord", justify="right")
        step_table.add_column("id", style="dim")
        step_table.add_column("type")
        step_table.add_column("description")
        step_table.add_column("parent", style="dim")
        step_table.add_column("branch")
        for st in result["steps"]:
            step_table.add_row(
                str(st["order"]) if st["order"] is not None else "",
                (st["id"] or "")[:8],
                st["step_type"] or "",
                st["description"] or "",
                (st["parent_step_id"] or "")[:8],
                st["parent_condition"] or "",
            )
        console.print(step_table)

    out.render(
        fmt,
        json_data={k: v for k, v in result.items() if k != "raw"},
        table=table,
        csv_rows=result["steps"],
        csv_columns=[
            out.Column("order", "order"),
            out.Column("step_type", "step_type"),
            out.Column("description", "description"),
            out.Column("parent_step_id", "parent_step_id"),
            out.Column("parent_condition", "parent_condition"),
        ],
    )


# The in-app agent cuts a command's output at 20,000 characters. Strings
# over `_ELIDE_OVER` always print as a stand-in; past `_FIT_UNDER` whole
# config blocks do too, largest first, until the read fits.
_ELIDE_OVER = 2000
_FIT_UNDER = 19_000
# Fields `type` and `parent_condition` already say.
_DERIVED_STEP_FIELDS = ("parent_yes_no", "prefix", "goal_type")


def _elide(value: Any, full: str) -> Any:
    """`value` with each long string, and each filter rule's `view_model` (the
    editor's layout), swapped for a marker naming the command `full` that
    prints it whole."""
    if isinstance(value, str) and len(value) > _ELIDE_OVER:
        return ELIDED.format(n=len(value), full=full)
    if isinstance(value, list):
        return [_elide(v, full) for v in value]
    if isinstance(value, dict):
        return {
            k: (
                ELIDED.format(n=out.json_size(v), full=full)
                if k == "view_model" and v
                else _elide(v, full)
            )
            for k, v in value.items()
        }
    return value


def _get_json(
    result: dict[str, Any],
    triggers: list[dict[str, Any]],
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    payload = result["payload"]
    api_name = result["api_name"]
    triggers = _elide(triggers, f"kizen automations get {api_name} --raw")
    steps = [
        {
            "key": s["key"],
            **_elide(
                {
                    k: v
                    for k, v in s.items()
                    if k != "key" and k not in _DERIVED_STEP_FIELDS
                },
                f"kizen automations steps get {api_name} {s['key']}",
            ),
        }
        for s in steps
    ]
    top = {
        "api_name": api_name,
        "name": result["name"],
        "id": result["id"],
        "revision": result["revision"],
        "active": result["active"],
        "type": payload["type"],
        "target_object": result["custom_object_name"],
        "user_description": payload.get("user_description", ""),
        "skip_non_working_days": payload["skip_non_working_days"],
    }
    for field in (
        "error_notification_email",
        "priority_rank",
        "trigger_throttle_seconds",
        "concurrency_limit",
        "concurrent_execution_behavior",
        "repeated_return_behavior",
    ):
        if payload.get(field) is not None:
            top[field] = payload[field]
    if result.get("is_callable") is not None:
        top["is_callable"] = result["is_callable"]
    return _fit(
        {
            **top,
            "variables": payload.get("variables", []),
            "outline": {
                "triggers": [
                    {
                        "order": t["order"],
                        "type": t["type"],
                        "description": t.get("description", ""),
                    }
                    for t in triggers
                ],
                "steps": [
                    {
                        "key": s["key"],
                        "type": s["type"],
                        "parent_key": s["parent_key"],
                        "branch": s["parent_condition"],
                        "description": s.get("description", ""),
                    }
                    for s in steps
                ],
            },
            "triggers": triggers,
            "steps": steps,
        }
    )


def _fit(result: dict[str, Any]) -> dict[str, Any]:
    """`result` cut to print under `_FIT_UNDER` characters. Config blocks go
    first, largest entry first; then whole entries shrink to their key (a
    trigger's order) and a stand-in. The outline always stays whole, and a
    stand-in left in a spec fails the dry run, so a read copied into an
    update can't drop a step."""
    api_name = result["api_name"]

    def full(section: str, entry: dict[str, Any]) -> str:
        if section == "steps":
            return f"kizen automations steps get {api_name} {entry['key']}"
        return f"kizen automations get {api_name} --raw"

    def blocks_elided(section: str, entry: dict[str, Any]) -> dict[str, Any]:
        return {
            k: (
                ELIDED.format(n=out.json_size(v), full=full(section, entry))
                if isinstance(v, dict | list) and v
                else v
            )
            for k, v in entry.items()
        }

    def stub(section: str, entry: dict[str, Any]) -> dict[str, Any]:
        ident = "key" if section == "steps" else "order"
        marker = ELIDED.format(n=out.json_size(entry), full=full(section, entry))
        return {ident: entry[ident], "elided": marker}

    entries = [
        (sec, i) for sec in ("steps", "triggers") for i in range(len(result[sec]))
    ]
    for cut in (blocks_elided, stub):
        for sec, i in sorted(entries, key=lambda e: -out.json_size(result[e[0]][e[1]])):
            if len(out.entry_per_line(result)) < _FIT_UNDER:
                return result
            result[sec][i] = cut(sec, result[sec][i])
    return result


@autos_app.command("llm-models")
def autos_llm_models(
    output: str = OUTPUT_OPTION,
    json_out: bool = JSON_OPTION,
) -> None:
    """List this business's enabled LLM models for call_llm/file_content_extraction/
    audio_transcription/condition llm_decision steps, with each provider's
    business_plugin_app_id. The CLI fills a step's business_plugin_app_id
    from this list, so a spec needs only model_name — see `kizen automations
    step-types show call_llm`.
    """
    fmt = out.resolve_format(output, json_out)
    with cli_errors():
        rows = auto_tools.list_llm_models()

    def table() -> None:
        t = Table(title="LLM models")
        t.add_column("provider")
        t.add_column("model_name")
        t.add_column("label")
        t.add_column("business_plugin_app_id")
        t.add_column("call", justify="center")
        t.add_column("decision", justify="center")
        t.add_column("extract", justify="center")
        t.add_column("transcribe", justify="center")
        t.add_column("deprecated", justify="center")
        for r in rows:
            t.add_row(
                r["provider_name"] or "",
                r["model_value"] or "",
                r["model_label"] or "",
                r["business_plugin_app_id"] or "[dim]—[/dim]",
                "✓" if r["supports_call"] else "·",
                "✓" if r["supports_decision"] else "·",
                "✓" if r["supports_extraction"] else "·",
                "✓" if r["supports_transcription"] else "·",
                "✓" if r["is_deprecated"] else "·",
            )
        console.print(t)

    out.render(
        fmt,
        json_data=rows,
        table=table,
        csv_rows=rows,
        csv_columns=[
            out.Column("provider_name", "provider"),
            out.Column("model_value", "model_name"),
            out.Column("model_label", "label"),
            out.Column("business_plugin_app_id", "business_plugin_app_id"),
            out.Column("supports_call", "call"),
            out.Column("supports_decision", "decision"),
            out.Column("supports_extraction", "extract"),
            out.Column("supports_transcription", "transcribe"),
            out.Column("is_deprecated", "deprecated"),
        ],
    )


@autos_app.command("roundtrip")
def autos_roundtrip(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    execute: bool = typer.Option(
        False,
        "--execute",
        "-x",
        help="PUT the translated payload back (intended no-op) and diff the "
        "result. Writes live: asks to confirm unless --yes.",
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the y/N confirmation prompt."
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit full result as JSON."),
    show_payload: bool = typer.Option(
        False, "--payload", help="Print the translated PUT payload."
    ),
) -> None:
    """Verify GET→PUT translation fidelity for one automation.

    Translates the live automation into a PUT payload and validates the
    step graph. With --execute, PUTs the payload unchanged, re-fetches, and
    reports semantic drift — an empty diff means the translator is faithful
    for every step/trigger type in this automation. Writes live: asks to
    confirm unless --yes, after a preview that PUTs nothing.
    """
    # Preview first, even under --yes: a warning says why the PUT will fail.
    with cli_errors(LookupError, PlanError):
        result = auto_tools.roundtrip_automation(api_name)
    print_warnings(result)
    if execute and not result["validation_problems"]:
        if not yes:
            (err_console if json_out else console).print(
                f"[bold]{api_name}[/bold] in {result['env']}  [dim](rev "
                f"{result['revision_before']}, {result['n_triggers']} triggers, "
                f"{result['n_steps']} steps)[/dim]"
            )
            _confirm_or_abort(
                "PUT this automation's translated payload back live?",
                yes=False,
                hint=f"Run `kizen automations roundtrip {api_name}` without "
                "--execute to preview only.",
            )
        with cli_errors(LookupError, PlanError):
            result = auto_tools.roundtrip_automation(api_name, execute=True)

    if json_out:
        out.emit_json(result)
    else:
        console.print(
            f"[bold]{result['api_name']}[/bold]  "
            f"[dim](rev {result['revision_before']}, "
            f"{result['n_triggers']} triggers, {result['n_steps']} steps)[/dim]"
        )
        if show_payload:
            out.emit_json(result["payload"])
        if result["validation_problems"]:
            console.print("[red]structural validation FAILED:[/red]")
            for p in result["validation_problems"]:
                console.print(f"  [red]-[/red] {p}")
        elif not result["executed"]:
            console.print(
                "[green]translated + client-side validated[/green] — dry "
                "run only. This does NOT prove the PUT will succeed: "
                "validation here is structural (the step graph), not the "
                "server's own field/dialect rules, so a payload can pass "
                "this check and still 400. Re-run with --execute to prove "
                "the round-trip live."
            )
        else:
            drift = result.get("drift") or []
            console.print(
                f"[dim]PUT ok — revision {result['revision_before']} → "
                f"{result.get('revision_after')}[/dim]"
            )
            if drift:
                console.print(f"[red]FAIL[/red] — {len(drift)} drift(s):")
                for d in drift:
                    console.print(
                        f"  [yellow]{escape(str(d['path']))}[/yellow]: "
                        f"{escape(repr(d['before']))} → {escape(repr(d['after']))}",
                        emoji=False,
                    )
            else:
                console.print("[green]PASS — zero semantic drift[/green]")

    if result["validation_problems"] or (
        result.get("executed") and result.get("drift")
    ):
        raise typer.Exit(code=1)


@autos_app.command(
    "diff",
    epilog="Spec shape (an AutomationDef: triggers + step graph): see `kizen docs show automation`",
)
def autos_diff(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    spec_file: str = typer.Option(
        "",
        "--spec-file",
        help="Path to JSON AutomationDef. Default: read from stdin.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit full result as JSON."),
) -> None:
    """Show what `automations update` from this spec would change on the
    live automation — read-only, no write is made.

    Triggers/steps are matched by `id` first (regardless of `key`/order),
    position among the rest as a fallback for a spec with no `id`s at all.
    `key`/`parent_key`/`prefix` are excluded from the comparison — they're
    per-side synthetic naming, not automation content — but a genuine
    reparenting still shows, compared by matched identity rather than raw
    key. Each line is labelled with the first octet of the step/trigger's
    `id` so it can be matched to what's visible in the UI; it is unique
    within one automation. Under `--json`, an added or removed step/trigger
    also carries its full `id` in the leaf value.
    """
    spec_dict, _from_stdin = _read_spec(spec_file)
    spec_api_name = spec_dict.get("api_name")
    if spec_api_name and spec_api_name != api_name:
        err_console.print(
            f"[red]error:[/red] spec api_name '{spec_api_name}' does not match "
            f"'{api_name}' — diffing against the wrong automation. Pass the "
            "spec's own api_name, or fix --spec-file."
        )
        raise typer.Exit(code=2)
    try:
        with cli_errors(LookupError, PlanError):
            result = auto_planners.diff_automation(spec_dict)
    except ValidationError as e:
        exit_spec_errors(e)

    print_warnings(result)
    if json_out:
        out.emit_json(result)
        return

    console.print(
        f"[bold]{result['api_name']}[/bold]  [dim](rev {result['revision']})[/dim]"
    )
    diff = result["diff"]
    if not diff:
        console.print("[green]no changes[/green] — update would be a no-op")
        return
    console.print(f"[yellow]{len(diff)} change(s):[/yellow]")
    for d in diff:
        console.print(
            f"  [yellow]{escape(str(d['path']))}[/yellow]: "
            f"{escape(repr(d['before']))} → {escape(repr(d['after']))}",
            emoji=False,
        )


def _step_label(step: dict[str, Any]) -> str:
    desc = (step.get("description") or step.get("user_description") or "").strip()
    if len(desc) > 72:
        desc = desc[:69] + "…"
    label = f"[bold]{step['key']}[/bold]"
    loop = step.get("step_loop")
    if step.get("type") == "loop" and loop:
        label += (
            f" [cyan]\\[for each {escape(str(loop.get('array_variable')))} as "
            f"{escape(str(loop.get('item_variable')))}][/cyan]"
        )
    goto = step.get("action_go_to_automation_step")
    if goto:
        target = goto.get("step_key") or goto.get("trigger_key") or "?"
        label += f" [cyan]→ {target}[/cyan]"
    if step.get("type") == "exit_loop":
        target = (step.get("action_exit_loop") or {}).get("step") or "innermost loop"
        label += f" [cyan]→ {escape(str(target))}[/cyan]"
    if step.get("should_skip_execution"):
        label += " [yellow](skipped)[/yellow]"
    if desc:
        label += f"  [dim]{desc}[/dim]"
    return label


def _render_step_tree(payload: dict[str, Any]) -> None:
    from rich.tree import Tree

    tree = Tree(f"[bold]{payload['name']}[/bold]  [dim]({payload['api_name']})[/dim]")
    trig_node = tree.add(f"[dim]triggers ({len(payload['triggers'])})[/dim]")
    for t in payload["triggers"]:
        desc = (t.get("description") or "").strip()
        trig_node.add(f"{t['key']}" + (f"  [dim]{desc[:60]}[/dim]" if desc else ""))
    if payload.get("variables"):
        var_node = tree.add(f"[dim]variables ({len(payload['variables'])})[/dim]")
        for v in payload["variables"]:
            var_node.add(f"{v.get('name')}  [dim]{v.get('data_type')}[/dim]")

    def add_children(node: Any, parent_key: str | None) -> None:
        for child in step_tools.children_of(payload, parent_key, branch=""):
            child_node = node.add(_step_label(child))
            descend(child_node, child)

    def add_loop_children(node: Any, loop_key: str) -> None:
        kids = step_tools.children_of(payload, loop_key, branch="")
        body = [k for k in kids if k["type"] != "next_or_finish"]
        if body:
            body_node = node.add("[dim]body[/dim]")
            for child in body:
                descend(body_node.add(_step_label(child)), child)
        for closer in (k for k in kids if k["type"] == "next_or_finish"):
            descend(node.add(_step_label(closer)), closer)

    def descend(node: Any, step: dict[str, Any]) -> None:
        for branch, style in (("yes", "green"), ("no", "red")):
            kids = step_tools.children_of(payload, step["key"], branch=branch)
            if kids:
                branch_node = node.add(f"[{style}]{branch}[/{style}]")
                for child in kids:
                    descend(branch_node.add(_step_label(child)), child)
        if step["type"] == "loop":
            add_loop_children(node, step["key"])
        else:
            add_children(node, step["key"])

    # The leading initialize_variable chain is always linear (the server
    # requires init-vars at the front), so render it flat instead of as a
    # one-step-deeper staircase per variable.
    frontier = step_tools.children_of(payload, None, branch="")
    while len(frontier) == 1 and frontier[0]["type"] == "initialize_variable":
        tree.add(_step_label(frontier[0]))
        frontier = step_tools.children_of(payload, frontier[0]["key"], branch="")
    for step in frontier:
        descend(tree.add(_step_label(step)), step)
    console.print(tree)


@autos_app.command("show")
def autos_show(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    json_out: bool = typer.Option(
        False, "--json", help="Emit the translated wire payload as JSON."
    ),
) -> None:
    """Render the automation as a step tree with stable step keys.

    The keys shown (`s07_condition`) are the handles the `steps`
    subcommands take. They are synthesized deterministically from the live
    step order, so re-running `show` after any change gives the fresh set.
    """
    with cli_errors(LookupError, PlanError, auto_tools.UntranslatedAutomation):
        result = auto_tools.show_automation(api_name)

    print_warnings(result)
    if json_out:
        out.emit_json(result)
        return
    console.print(
        f"[dim]rev {result['revision']}, "
        f"{'active' if result['active'] else 'inactive'}, "
        f"for {result['custom_object_name'] or 'global'}[/dim]"
    )
    _render_step_tree(result["payload"])


def _parse_start_variables(var: list[str], vars_json: str | None) -> dict[str, Any]:
    """Merge --vars-json ({name: value}) with repeatable --var name=value.

    --var wins on conflict. Returns an empty dict when neither is given.
    """
    variables: dict[str, Any] = {}
    if vars_json:
        try:
            parsed = json.loads(vars_json)
        except json.JSONDecodeError as e:
            raise typer.BadParameter(f"--vars-json is not valid JSON: {e}") from e
        if not isinstance(parsed, dict):
            raise typer.BadParameter(
                "--vars-json must be a JSON object mapping variable name → value."
            )
        variables.update(parsed)
    for item in var:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise typer.BadParameter(f"--var must be name=value (got {item!r}).")
        variables[name] = value
    return variables


def _print_start_result(result: dict[str, Any]) -> None:
    """The human-readable rendering of a `start_automation()`-shaped result —
    unchanged from before `--wait` existed. Factored out so both the
    no-`--wait` path and the end of a `--wait` run print identically."""
    exec_id = result.get("execution_id")
    overrides = result.get("variable_overrides") or []
    if exec_id:
        console.print(f"[green]started[/green]  execution_id={exec_id}")
        # Kizen answers a start a concurrency limit holds back with the run
        # already `blocked` or `cancelled`. After `--wait`, say so only while
        # the run is still where the start left it.
        execution = (result.get("raw") or {}).get("execution")
        start_status = execution.get("status") if isinstance(execution, dict) else None
        note = status_note(start_status, at_start=True)
        if note and result.get("status", start_status) == start_status:
            console.print(note)
        entity = result.get("client_id") or result.get("record_id")
        if entity:
            target = "client_id" if result.get("client_id") else "record_id"
            console.print(f"[dim]on:[/dim] {target}={entity}")
        else:
            console.print("[dim]on:[/dim] (global — no record)")
        if overrides:
            seeded = ", ".join(f"{o['variable_name']}={o['value']}" for o in overrides)
            console.print(f"[dim]seeded:[/dim] {seeded}")
        if result.get("return_values"):
            returned = ", ".join(
                f"{name}={value.get('display_value') or ''}"
                for name, value in result["return_values"].items()
            )
            console.print(f"[dim]returned:[/dim] {escape(returned)}", emoji=False)
        console.print(f"[dim]View it with:[/dim] kizen automations runs view {exec_id}")
    else:
        console.print("[yellow]started — no execution ID in response[/yellow]")
        console.print(
            out.dumps_json(result.get("raw")),
            markup=False,
            emoji=False,
            soft_wrap=True,
        )


# Fixed, not a flag: the queue-latency data (§0's runtime table) shows gaps up
# to 10+ minutes between steps on a real chain. At the default 5s poll
# interval that's ~120 polls of dead air — a heartbeat keeps that from
# reading as a hang without growing the flag surface for a value the timing
# data already justifies picking once.
_HEARTBEAT_INTERVAL_S = 30.0


class _RunStream:
    """The `on_poll` callback for `start --wait`: fetches step history once
    per poll (a second GET beyond the status poll `wait_for_execution()`
    already makes — see this item's notes on that trade-off) and prints only
    what's new since the last poll, deduped by the history row's `id`
    (BCLI-012's addition to `get_execution_history()`), falling back to the
    row's position if `id` is ever absent. Prints a throttled heartbeat
    instead of nothing during a real gap between steps.

    Lives here, not in `tools/automations.py` — no `rich`/`console` import
    exists under `tools/`, and this keeps it that way.
    """

    def __init__(self, *, show_logs: bool) -> None:
        self.show_logs = show_logs
        self._seen: set[Any] = set()
        self._start = time.monotonic()
        self._last_line = self._start
        self._consecutive_history_errors = 0

    def __call__(self, poll_summary: dict[str, Any]) -> None:
        execution_id = poll_summary.get("execution_id")
        if not execution_id:
            return
        try:
            history = auto_tools.get_execution_history(execution_id)
        except KizenAPIError as exc:
            # Same tolerance wait_for_execution's own status poll gives
            # itself (tools/automations.py): a network blip or 5xx here is
            # transient — skip this poll's render rather than raise on_poll
            # out of wait_for_execution and abort a run that is otherwise
            # healthy. A 4xx, or a run of failures past the same budget the
            # status poll uses, is not transient and is allowed to propagate
            # — deliberately: a persistently broken history endpoint should
            # surface as a real error, not degrade into silence for the rest
            # of a long wait.
            if exc.status_code and exc.status_code < 500:
                raise
            self._consecutive_history_errors += 1
            if (
                self._consecutive_history_errors
                > auto_tools.MAX_CONSECUTIVE_POLL_ERRORS
            ):
                raise
            return
        self._consecutive_history_errors = 0
        new_rows = []
        for i, row in enumerate(history, 1):
            key = row.get("id")
            if key is None:
                key = i
            if key in self._seen:
                continue
            self._seen.add(key)
            new_rows.append((i, row))

        if new_rows:
            for i, row in new_rows:
                status = escape(f"[{row.get('status') or ''}]")
                line = (
                    f"[dim]#{i}[/dim] {escape(str(row.get('kind') or ''))} "
                    f"{escape(str(row.get('type') or ''))} — "
                    f"{escape(str(row.get('description') or ''))} {status}"
                )
                duration = history_duration(row)
                if duration:
                    line += f" ({duration})"
                console.print(line, emoji=False)
                if self.show_logs and row.get("detailed_log") is not None:
                    # BCLI-012's own per-row renderer — the same {"stdout",
                    # "traceback"}/logs-key/JSON-fallback formatting `runs
                    # logs` uses, called rather than duplicated.
                    print_step_log(i, row)
            self._last_line = time.monotonic()
            return

        if time.monotonic() - self._last_line >= _HEARTBEAT_INTERVAL_S:
            elapsed = time.monotonic() - self._start
            run_status = poll_summary.get("status")
            phrase = (
                "waiting for an earlier run"
                if run_status == "blocked"
                else f"still {run_status or 'unknown'}"
            )
            console.print(
                f"[dim]…{phrase} — {elapsed:.0f}s elapsed, "
                f"poll {poll_summary.get('polls')}[/dim]"
            )
            self._last_line = time.monotonic()


@autos_app.command("start")
def autos_start(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    record_id: str = typer.Option(
        None,
        "--record",
        "-r",
        help="Record/contact UUID to run on. Omit for global (record-less) automations.",
    ),
    var: list[str] = typer.Option(
        [],
        "--var",
        help="Seed a variable for this run: --var name=value (repeatable). "
        "Value is sent as a string; the server coerces it by the variable's type.",
    ),
    vars_json: str | None = typer.Option(
        None,
        "--vars-json",
        help="Seed variables from a JSON object, e.g. '{\"org_match\": true}'. "
        "Merged with --var (--var wins on conflict).",
    ),
    wait: bool = typer.Option(
        False,
        "--wait/--no-wait",
        help="Block until the run reaches a terminal status, streaming step "
        "status as it arrives.",
    ),
    timeout: float = typer.Option(
        900.0,
        "--timeout",
        help="With --wait: seconds to wait before giving up (0 = no deadline).",
    ),
    poll_interval: float = typer.Option(
        5.0,
        "--poll-interval",
        help="With --wait: seconds between polls.",
    ),
    show_logs: bool = typer.Option(
        False,
        "--show-logs",
        help="Print each new step's detailed_log once that step finishes — a "
        "code_step's log is only available then, not while it's still "
        "running. Implies --wait.",
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the y/N confirmation prompt."
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Trigger an automation, optionally on a record and seeding variables.

    Must use the automation api_name (not UUID) — the endpoint returns
    execution: null when a UUID is passed instead. `--var` / `--vars-json`
    override the automation's variable values for this run (validated against
    the automation's declared variables), which is the way to exercise it with
    a known input. The `--record` id is routed to the API's client_id for
    contact automations and record_id otherwise; it is optional for global
    (record-less) automations and required for record-based ones.

    Runs live outside the plan gate and can't be undone, so it asks y/N
    first (`--yes` skips). The rule: `kizen docs show operating`, rule 3.

    `--wait` blocks until the run finishes, printing each new step's status
    the moment it appears (a dim heartbeat during a real gap between steps —
    see `kizen docs show automation-runtime`'s "Watching a run" for the
    timeout/status vocabulary this shares with `runs view --wait`).
    `--show-logs` additionally prints each step's `detailed_log` once that
    step finishes (a `code_step`'s log is released only on completion, not
    incrementally) and implies `--wait`. `--timeout`/`--poll-interval` mirror
    `runs view --wait`'s flags of the same name. Exit code mirrors `runs view
    --wait`: `completed` → 0, `failed`/`cancelled` → 1, a timeout or any
    `paused*` status → 3 (the wait ended without the run finishing, not
    necessarily a failure).
    """
    effective_wait = wait or show_logs
    if effective_wait and timeout < 0:
        raise typer.BadParameter("--timeout must be >= 0 (0 = no deadline).")
    if effective_wait and poll_interval <= 0:
        raise typer.BadParameter("--poll-interval must be > 0.")

    variables = _parse_start_variables(var, vars_json)

    if not yes:
        with cli_errors():
            env = load_env_config().name
        _confirm_or_abort(
            f"Start {api_name} in {env} on {record_id or 'global'} with "
            f"{len(variables)} seeded variable(s)? It runs live and can't be undone.",
            yes=False,
            hint=f"Check it with `kizen automations show {api_name}`, then re-run "
            "with --yes.",
        )

    if not effective_wait:
        # Byte-for-byte identical to `start` before `--wait` existed: exactly
        # one call to start_automation(), same output, exit 0 always.
        with cli_errors(LookupError):
            result = auto_tools.start_automation(
                api_name, record_id, variables=variables or None
            )
        if json_out:
            out.emit_json(result)
            return
        _print_start_result(result)
        return

    on_poll = None if json_out else _RunStream(show_logs=show_logs)
    with cli_errors(LookupError):
        result = auto_tools.start_and_wait(
            api_name,
            record_id,
            variables=variables or None,
            wait=True,
            timeout=timeout,
            poll_interval=poll_interval,
            on_poll=on_poll,
        )

    execution_id = result.get("execution_id")
    if show_logs and json_out and execution_id:
        result = {**result, "steps": auto_tools.get_execution_history(execution_id)}

    if json_out:
        out.emit_json(result)
    else:
        _print_start_result(result)
        if execution_id:
            # Same "avoid failure language" outcome message runs view --wait
            # prints — reused, not a second copy.
            print_wait_outcome(execution_id, result, timeout)

    # BCLI-012's completed/failed/cancelled/timeout/paused -> exit-code
    # mapping, reused as-is — no second copy of it here.
    exit_code = wait_exit_code(result)
    if exit_code:
        raise typer.Exit(code=exit_code)


# ---------------------------------------------------------------------------
# automation diagnostics — modification history / failure history
# ---------------------------------------------------------------------------


@autos_app.command("modification-history")
def autos_modification_history(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    date_from: str = typer.Option("", "--from", help="ISO datetime lower bound."),
    date_to: str = typer.Option("", "--to", help="ISO datetime upper bound."),
    event_type: list[str] = typer.Option(
        [], "--event-type", help="Filter by event type (repeatable)."
    ),
    search: str = typer.Option("", "--search", help="Free-text search."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Who changed this automation, when, and what changed."""
    with cli_errors(LookupError):
        results = auto_tools.get_modification_history(
            api_name,
            date_from=date_from or None,
            date_to=date_to or None,
            event_type=event_type or None,
            search=search or None,
        )
    if json_out:
        out.emit_json(results)
        return
    table = Table(title=f"Modification history — {api_name}")
    table.add_column("when")
    table.add_column("event")
    table.add_column("by")
    for r in results:
        initiator = r.get("initiator") or {}
        by = initiator.get("email") or " ".join(
            filter(None, (initiator.get("first_name"), initiator.get("last_name")))
        )
        table.add_row(
            r.get("created", ""),
            r.get("type_display_name") or r.get("type_name", ""),
            by,
        )
    console.print(table)
    if not results:
        console.print("[dim]no modification history[/dim]")


@autos_app.command("failures")
def autos_failures(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Recent step-failure history for an automation."""
    with cli_errors(LookupError):
        results = auto_tools.get_failures_history(api_name)
    if json_out:
        out.emit_json(results)
        return
    if not results:
        console.print("[dim]no recorded failures[/dim]")
        return
    out.emit_json(results)
