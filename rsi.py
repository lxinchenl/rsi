"""List candidate versions, run a selected Agent, or display a saved trace."""

import argparse
import importlib
import json
import re
import sys
from pathlib import Path

from rsi_console import RunDisplay, view_trace
from rsi_workspaces import edit_workspace, list_workspaces, register_workspace, remove_workspace


PROJECT = Path(__file__).resolve().parent
CANDIDATES = PROJECT / "candidates"
INITIAL = "initial"


def candidate_path(name):
    if name == INITIAL or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError(f"Invalid candidate version: {name}")
    path = (CANDIDATES / name).resolve()
    if path.parent != CANDIDATES.resolve():
        raise ValueError(f"Candidate path escapes candidates/: {name}")
    return path


def version_path(name):
    path = PROJECT if name == INITIAL else candidate_path(name)
    if not (path / "rsi_agents" / "executor.py").is_file():
        raise ValueError(f"Unknown version: {name}. Run 'python rsi.py tree'.")
    return path


def print_tree():
    parents = {INITIAL: None}
    if CANDIDATES.is_dir():
        for path in sorted(CANDIDATES.iterdir()):
            if path.resolve().parent != CANDIDATES.resolve() or not (path / "rsi_agents" / "executor.py").is_file():
                continue
            metadata = path / "version.json"
            parents[path.name] = json.loads(metadata.read_text(encoding="utf-8-sig")).get("parent") if metadata.is_file() else None

    visited = set()

    def visit(name, prefix="", branch="", suffix=""):
        visited.add(name)
        print(f"{prefix}{branch}{name}{suffix}")
        children = [key for key, parent in parents.items() if parent == name and key not in visited]
        indent = prefix + ("   " if branch == "└─ " else "│  " if branch else "")
        for index, child in enumerate(children):
            if child not in visited:
                visit(child, indent, "└─ " if index == len(children) - 1 else "├─ ")

    visit(INITIAL)
    for name, parent in parents.items():
        if name not in visited:
            visit(name, suffix=f" (unlinked parent: {parent or 'unknown'})")


def observe_version(path, display):
    sys.path.insert(0, str(path))
    runtime = importlib.import_module("rsi_agents.runtime")
    run_agent = runtime.run_agent

    def observed(system, task, entries, max_turns, *, model=None, on_event=None, **kwargs):
        call_model = runtime.chat if model is None else model

        def model_with_progress(messages, tools):
            display.start_turn(max_turns)
            return call_model(messages, tools)

        def record(event):
            if on_event is not None:
                on_event(event)
            display.record(event)

        kwargs["show_progress"] = False
        return run_agent(
            system, task, entries, max_turns,
            model=model_with_progress, on_event=record, **kwargs,
        )

    runtime.run_agent = observed


def run_version(args, display):
    path = version_path(args.version)
    output = candidate_path(args.out) if args.command == "meta" else None
    observe_version(path, display)
    state_dir = args.state_dir.resolve() if args.state_dir else None
    if args.command == "run":
        executor = importlib.import_module("rsi_agents.executor")
        return executor.execute(args.task, args.workspace, args.turns, state_dir=state_dir)
    meta = importlib.import_module("rsi_agents.meta_agent")
    return meta.propose(args.goal, output, args.turns, state_dir=state_dir, batch=args.batch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tree", help="Show candidate parent relationships")
    workspace = commands.add_parser("workspace", help="Manage reusable workspace snapshots")
    workspace_commands = workspace.add_subparsers(dest="workspace_command", required=True)
    add = workspace_commands.add_parser("add", help="Register a snapshot of a folder under a unique name")
    add.add_argument("name")
    add.add_argument("folder", type=Path)
    add.add_argument("--description", default="")
    listing = workspace_commands.add_parser("list", help="List registered workspaces")
    listing.add_argument("--json", action="store_true", help="Emit metadata as JSON")
    edit = workspace_commands.add_parser("edit", help="Change a registered workspace name or description")
    edit.add_argument("current_name", metavar="name")
    edit.add_argument("--name", dest="new_name", help="New name")
    edit.add_argument("--description", help="New description. Use an empty string to clear it.")
    remove = workspace_commands.add_parser("remove", help="Delete a registered workspace snapshot")
    remove.add_argument("name")
    run = commands.add_parser("run", help="Run the Executor from a selected version")
    batch = commands.add_parser("run-batch", help="Run several Executor tasks in parallel")
    meta = commands.add_parser("meta", help="Generate a new version from a selected parent")
    for command in (run, batch, meta):
        command.add_argument("--version", default=INITIAL)
        command.add_argument("--turns", type=int, default=16)
    for command in (run, meta):
        command.add_argument("--state-dir", type=Path)
        command.add_argument("--html", type=Path, help="Save the display as an HTML report")
    run.add_argument("--workspace", required=True, help="Registered workspace name")
    run.add_argument("task")
    batch.add_argument("--tasks", type=Path, required=True, help="JSON array of registered workspace names and prompts")
    batch.add_argument("--jobs", type=int, default=2, help="Maximum parallel tasks (default: 2)")
    meta.add_argument("--out", required=True, help="New candidate version name")
    meta.add_argument("--batch", type=Path, help="Executor batch.json to inspect")
    meta.add_argument("goal")
    view = commands.add_parser("view", help="Display a saved JSONL trace")
    view.add_argument("trace", type=Path)
    view.add_argument("--html", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "tree":
            print_tree()
            return
        if args.command == "workspace":
            if args.workspace_command == "add":
                print(register_workspace(PROJECT, args.name, args.folder, args.description))
            elif args.workspace_command == "edit":
                updated = edit_workspace(PROJECT, args.current_name, new_name=args.new_name,
                                         description=args.description)
                print(f"Updated workspace {updated['name']}")
            elif args.workspace_command == "remove":
                print(f"Removed workspace {remove_workspace(PROJECT, args.name)}")
            else:
                records = list_workspaces(PROJECT)
                if args.json:
                    print(json.dumps(records, ensure_ascii=False, indent=2))
                elif not records:
                    print("No registered workspaces.")
                else:
                    for item in records:
                        description = " ".join(item["description"].split())
                        print(item["name"] + (f"\t{description}" if description else ""))
            return
        if args.command == "run-batch":
            sys.path.insert(0, str(version_path(args.version)))
            runner = importlib.import_module("rsi_agents.batch")
            index, completed = runner.run_batch(args.tasks, args.jobs, args.turns)
            print(index)
            if not completed:
                parser.exit(1, "RSI: some batch tasks failed. See batch.json.\n")
            return
        if args.html and args.html.exists():
            raise FileExistsError(f"HTML output already exists: {args.html}")
        if args.command == "view" and args.html and args.html.resolve() == args.trace.resolve():
            raise ValueError("Use separate paths for the trace and HTML output.")
        display = RunDisplay(args.html, replay=args.command == "view", meta=args.command == "meta")
        if args.command == "view":
            title = f"轨迹回放 · {args.trace.name}"
        else:
            role = "Executor" if args.command == "run" else "Meta-Agent"
            title = f"{role} · {args.version}"
        try:
            if args.command == "view":
                view_trace(args.trace, display)
            else:
                display.finish(run_version(args, display))
        finally:
            display.save_html(title)
    except (OSError, RuntimeError, SyntaxError, ValueError) as error:
        parser.exit(1, f"RSI: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "\nRSI: interrupted\n")


if __name__ == "__main__":
    main()
