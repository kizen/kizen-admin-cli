"""`kizen automations steps` — patch one step via GET → translate → mutate → PUT."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import typer
from pydantic import ValidationError
from rich.markup import escape

from kizen_builder import output as out
from kizen_builder.cli._mutations import _confirm_or_abort, _read_spec
from kizen_builder.cli._shared import (
    cli_errors,
    console,
    err_console,
    exit_spec_errors,
    exit_spec_problems,
)
from kizen_builder.cli.automations import autos_app, print_warnings
from kizen_builder.tools import automations as auto_tools
from kizen_builder.tools import steps as step_tools
from kizen_builder.tools.findings import SpecProblems
from kizen_builder.tools.planners.automations import (
    _block_field_for,
    step_planned_defaults,
)
from kizen_builder.tools.plans import PlanError

steps_app = typer.Typer(
    help=(
        "Step-level surgery on one automation. Each verb fetches live state, "
        "mutates one node of the translated payload, validates the whole step "
        "graph, and PUTs atomically. Step keys come from "
        "`kizen automations show`."
    ),
    no_args_is_help=True,
)
autos_app.add_typer(steps_app, name="steps")


def _detect_message_auto_versions(diff: list[dict[str, Any]]) -> list[str]:
    """Surface auto-versioned automation-message resources as their own
    callout, instead of letting them hide inside a large per-field diff dump.

    Kizen silently clones a message (`notify_member_via_email`/
    `send_related_contact_email`'s `email` association) when it's referenced
    by more than one live step — e.g. adding a second step that points at an
    already-used message causes the FIRST step's message id/name to change
    underneath it, even though that step wasn't directly touched by this
    patch. Detected by pairing up `<prefix>.email.id` / `<prefix>.email.name`
    changes that land on the same step path.
    """
    by_prefix: dict[str, dict[str, Any]] = {}
    for d in diff:
        for suffix in (".email.id", ".email.name"):
            if d["path"].endswith(suffix):
                prefix = d["path"][: -len(suffix)]
                by_prefix.setdefault(prefix, {})[suffix] = d
    callouts = []
    for prefix, changes in sorted(by_prefix.items()):
        name_change = changes.get(".email.name")
        id_change = changes.get(".email.id")
        if name_change and id_change:
            callouts.append(
                f"automation_message auto-versioned at [yellow]{prefix}[/yellow]: "
                f"{name_change['before']!r} → {name_change['after']!r} "
                f"(id {id_change['before']!r} → {id_change['after']!r})"
            )
    return callouts


def _with_defaults(report: dict[str, Any], defaults: list[str]) -> dict[str, Any]:
    return {**report, "defaults": defaults} if defaults else report


def _print_step_keys(result: dict[str, Any], subject: str | None, *, when: str) -> None:
    """The patched step's key after the write, and every step's key when the
    write shifts any of them (an insert or remove renumbers what follows)."""
    step_keys = result.get("step_keys") or {}
    if subject in step_keys:
        console.print(f"step key {when}: {step_keys[subject]}")
    if any(k != v for k, v in step_keys.items()):
        console.print(f"keys {when}: {', '.join(step_keys.values())}")


def _run_step_patch(
    api_name: str,
    mutate: Callable[[dict[str, Any], dict[str, Any], list[str]], Any],
    dry_run: bool,
    yes: bool,
    json_out: bool,
    stdin_consumed: bool = False,
    subject: Callable[[Any], str] | None = None,
) -> None:
    """Preview → confirm → apply loop for step-level patches.

    The apply re-runs the whole GET→mutate→validate pipeline against fresh
    live state (plans are ephemeral); last_revision makes a concurrent edit
    between preview and apply fail loudly instead of clobbering.
    ``mutate`` adds the spec check's warnings to its third argument; they go
    beside the report, not in it. ``subject`` names the patched step's key in
    the report, for the key it ends up with.
    """

    def patch(execute: bool) -> dict[str, Any]:
        warnings: list[str] = []
        try:
            with cli_errors(LookupError, PlanError):
                try:
                    result = auto_tools.patch_steps(
                        api_name,
                        lambda payload, raw: mutate(payload, raw, warnings),
                        execute=execute,
                    )
                except SpecProblems as e:
                    exit_spec_problems(e, json_out)
        except ValidationError as e:
            exit_spec_errors(e)
        if warnings:
            result["warnings"] = [*result.get("warnings", []), *warnings]
        return result

    preview = patch(execute=False)
    subject_key = subject(preview["report"]) if subject else None
    print_warnings(preview)

    if not json_out:
        console.print(
            f"[bold]{api_name}[/bold]  [dim](rev {preview['revision_before']}, "
            f"{len(preview['payload']['steps'])} steps after patch)[/dim]"
        )
        console.print(
            out.dumps_json(preview["report"]),
            markup=False,
            emoji=False,
            soft_wrap=True,
        )
        if preview["validation_problems"]:
            console.print("[red]step graph INVALID — refusing to apply:[/red]")
            for p in preview["validation_problems"]:
                console.print(f"  [red]-[/red] {p}")
        else:
            _print_step_keys(preview, subject_key, when="after the write")
    if preview["validation_problems"]:
        if json_out:
            out.emit_json(preview)
        raise typer.Exit(code=1)

    if dry_run:
        if json_out:
            out.emit_json(preview)
        else:
            console.print("[green]validated[/green] — dry run, nothing applied")
        return

    _confirm_or_abort(
        "Apply this step patch?",
        yes=yes,
        hint="Preview with --dry-run, then re-run with --yes.",
        stdin_consumed=stdin_consumed,
    )

    result = patch(execute=True)

    if json_out:
        out.emit_json(result)
        return
    if not result["executed"]:
        console.print("[red]graph invalid at apply time:[/red]")
        for p in result["validation_problems"]:
            console.print(f"  [red]-[/red] {p}")
        raise typer.Exit(code=1)
    console.print(
        f"[green]PUT ok[/green] — revision {result['revision_before']} → "
        f"{result['revision_after']}"
    )
    _print_step_keys(result, subject_key, when="now")
    diff = result.get("diff") or []
    for callout in _detect_message_auto_versions(diff):
        console.print(f"[bold yellow]![/bold yellow] {callout}")
    console.print(f"[bold]what changed[/bold] ({len(diff)} semantic diff(s)):")
    for d in diff[:15]:
        console.print(
            f"  [yellow]{escape(str(d['path']))}[/yellow]: "
            f"{escape(repr(d['before']))} → {escape(repr(d['after']))}",
            emoji=False,
        )
    if len(diff) > 15:
        console.print(
            f"  [dim]… and {len(diff) - 15} more — the diff is positional, so "
            "an insert/remove mid-graph shifts every later step; verify with "
            "`kizen automations show` (or re-run with --json for the full "
            "diff)[/dim]"
        )
    if not diff:
        console.print(
            "  [yellow]none — the patch was a semantic no-op. "
            "Check that this was intended.[/yellow]"
        )


@steps_app.command("get")
def steps_get(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    key: str = typer.Argument(..., help="Step key from `kizen automations show`."),
) -> None:
    """Print one step's wire JSON — the starting point for `steps edit`."""
    with cli_errors(LookupError, PlanError, auto_tools.UntranslatedAutomation):
        result = auto_tools.show_automation(api_name)
        step = step_tools.find_step(result["payload"], key)
    out.emit_json(step)


@steps_app.command(
    "edit",
    epilog="Patch shape (one step; start from 'steps get'): see `kizen docs show automation-step`",
)
def steps_edit(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    key: str = typer.Argument(..., help="Step key from `kizen automations show`."),
    spec_file: str = typer.Option(
        "", "--spec-file", help="JSON patch file. Default: read from stdin."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without applying."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the y/N confirmation."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Patch one step: top-level keys in the JSON replace the step's.

    A config block (`action_*` / `step_*`) replaces wholesale — start
    from `steps get` output and modify. The exceptions: a `stop_execution`
    block keeps the live value of a key it leaves out, and a stop with no
    action gets `stop_and_complete`; an AI step keeps its `output_format` and
    `fallback_model_name` unless you set them to null; a code or plugin step
    keeps its live `secrets` when the block leaves them out. Blocks accept the
    same authoring shapes as create specs (field_refs resolve against the live
    env).
    `key` and `type` are immutable; re-parenting via `parent_key` /
    `parent_yes_no` is allowed and graph-validated.
    """
    patch, from_stdin = _read_spec(spec_file)

    def mutate(
        payload: dict[str, Any], raw: dict[str, Any], warnings: list[str]
    ) -> Any:
        step = step_tools.find_step(payload, key)
        target_object = (raw.get("custom_object") or {}).get("name")
        checked = {k: v for k, v in patch.items() if k != "type"}
        warnings += auto_tools.check_step_spec(
            {**checked, "key": key, "step_type": step["type"]},
            payload,
            target_object,
            live_step=step,
        )
        normalized = auto_tools.normalize_step_patch(
            dict(patch), key, step["type"], payload, target_object, warnings
        )
        cfg = _block_field_for(step["type"])
        # An edit keeps live secrets; the other defaults it chooses again.
        live = step.get(cfg) if step["type"] == "plugin_code_step" else None
        defaults = step_planned_defaults(
            key, step["type"], patch.get(cfg) or {}, normalized.get(cfg) or {}, live
        )
        report = step_tools.edit_step(payload, key, normalized)
        return _with_defaults(report, defaults)

    _run_step_patch(
        api_name, mutate, dry_run, yes, json_out, from_stdin, subject=lambda _: key
    )


@steps_app.command(
    "add",
    epilog=(
        "Step spec shape (one AutomationDef step): see `kizen docs show "
        "automation-step`. A step to start from: `kizen automations step-types "
        "show <type> --variant <name>`."
    ),
)
def steps_add(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    parent: str = typer.Option(
        "", "--parent", help="Step key to attach under. Omit with --root."
    ),
    root: bool = typer.Option(
        False,
        "--root",
        help="Insert as the new first step (old root becomes its child).",
    ),
    branch: str = typer.Option(
        "",
        "--branch",
        help="'yes' or 'no' — required branch when parent is a condition/goal.",
    ),
    leaf: bool = typer.Option(
        False,
        "--leaf",
        help="Append as a leaf instead of inserting into the chain "
        "(parent's existing children stay put).",
    ),
    adopt_branch: str = typer.Option(
        "",
        "--adopt-branch",
        help="'yes' or 'no' — the branch the parent's existing children "
        "continue on when the new step is a condition or goal.",
    ),
    spec_file: str = typer.Option(
        "", "--spec-file", help="JSON step spec file. Default: read from stdin."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without applying."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the y/N confirmation."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Insert one step. The spec is a single AutomationDef step (step_type +
    config block; field_refs welcome); placement comes from the flags, and
    by default the parent's existing children move under the new step, except
    a next_or_finish or merge_branches, which stays on its loop or group. A
    loop comes with its next_or_finish and a new `<array>_item` variable, and
    the parent's children follow the next_or_finish. A new condition or goal
    that adopts children needs --adopt-branch yes|no for the branch they
    continue on."""
    if bool(parent) == root:
        err_console.print("[red]error:[/red] pass exactly one of --parent or --root")
        raise typer.Exit(code=2)
    spec, from_stdin = _read_spec(spec_file)

    def mutate(
        payload: dict[str, Any], raw: dict[str, Any], warnings: list[str]
    ) -> Any:
        target_object = (raw.get("custom_object") or {}).get("name")
        parent_key, adopt = parent or None, not leaf
        warnings += auto_tools.check_step_spec(spec, payload, target_object)
        defaults: list[str] = []
        if spec.get("step_type") == "loop":
            loop, closer, item = auto_tools.build_wire_loop(
                spec, payload, target_object
            )
            report = step_tools.insert_loop(
                payload, loop, closer, item, parent_key, branch, adopt, adopt_branch
            )
        else:
            wire = auto_tools.build_wire_step(spec, payload, target_object, warnings)
            step_type = spec["step_type"]
            cfg = _block_field_for(step_type)
            defaults = step_planned_defaults(
                wire["key"], step_type, spec.get(cfg) or {}, wire.get(cfg) or {}
            )
            report = step_tools.insert_step(
                payload, wire, parent_key, branch, adopt, adopt_branch
            )
        return _with_defaults(report, defaults)

    _run_step_patch(
        api_name,
        mutate,
        dry_run,
        yes,
        json_out,
        from_stdin,
        subject=lambda report: report["key"],
    )


@steps_app.command("remove")
def steps_remove(
    api_name: str = typer.Argument(..., help="Automation api_name."),
    key: str = typer.Argument(..., help="Step key from `kizen automations show`."),
    cascade: bool = typer.Option(
        False, "--cascade", help="Also remove every descendant of the step."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without applying."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the y/N confirmation."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Splice one step out of the graph (children adopt its parent, go_to
    references retarget). A condition or goal with children, or a loop with a
    body, needs --cascade. A loop with an empty body goes with its
    next_or_finish, which goes only with its loop."""

    def mutate(payload: dict[str, Any], raw: dict[str, Any], _: list[str]) -> Any:
        return step_tools.remove_step(payload, key, cascade=cascade)

    _run_step_patch(api_name, mutate, dry_run, yes, json_out)
