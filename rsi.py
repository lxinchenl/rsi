"""List candidate versions, run a selected Agent, or display a saved trace."""

import argparse
import json
import re
import sys
from functools import partial
from pathlib import Path

from rsi_console import RunDisplay, docker_engine_text, docker_status_text, print_registry, view_trace
from rsi_tasks import list_tasks, resolve_tasks, save_task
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


def run_version(args, display, view=None):
    from rsi_docker import DockerBackend
    from rsi_sandbox_runs import execute, propose

    path = version_path(args.version)
    output = candidate_path(args.out) if args.command == "meta" else None
    state_dir = args.state_dir.resolve() if args.state_dir else None

    def progress(turn, budget, message):
        if message in {"请求模型", "压缩上下文"}:
            display.start_turn(budget)

    backend = DockerBackend(PROJECT)
    print(f"[Docker] {docker_engine_text(backend.info)}", file=sys.stderr, flush=True)
    shared = {"state_dir": state_dir, "record": display.record, "show_progress": progress}
    if view is not None:
        view.engine = backend.info
        shared.update(record=view.record, show_progress=view.progress, on_start=view.trace_started,
                      on_directories=view.set_directories)
    if args.command == "run":
        return execute(backend, path, args.version, args.task, args.workspace, args.turns, **shared)
    return propose(backend, path, args.version, args.goal, output, args.turns, batch=args.batch, **shared)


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
    edit.add_argument("--verifier", help="Bind a registered verifier. Use an empty string to clear it.")
    remove = workspace_commands.add_parser("remove", help="Delete a registered workspace snapshot")
    remove.add_argument("name")
    task = commands.add_parser("task", help="Manage registered task prompts and bindings")
    task_commands = task.add_subparsers(dest="task_command", required=True)
    task_add = task_commands.add_parser("add", help="Register a task")
    task_edit = task_commands.add_parser("edit", help="Edit a registered task")
    task_edit.add_argument("--name", dest="new_name", help="New task name")
    for command in (task_add, task_edit):
        command.add_argument("name")
        command.add_argument("--workspace", required=command is task_add)
        command.add_argument("--verifier", required=command is task_add)
        prompt = command.add_mutually_exclusive_group(required=command is task_add)
        prompt.add_argument("--prompt", help="Task instructions")
        prompt.add_argument("--prompt-file", type=Path, help="Read instructions from a UTF-8 file")
    task_list = task_commands.add_parser("list", help="List tasks, prompts and bindings")
    task_list.add_argument("--json", action="store_true")
    verifier = commands.add_parser("verifier", help="Manage versioned verifier bundles")
    verifier_commands = verifier.add_subparsers(dest="verifier_command", required=True)
    verifier_add = verifier_commands.add_parser("add", help="Register a verifier file or folder")
    verifier_update = verifier_commands.add_parser("update", help="Update a verifier registration")
    for subcommand in (verifier_add, verifier_update):
        subcommand.add_argument("name")
        subcommand.add_argument("source", type=Path, nargs=None if subcommand is verifier_add else "?")
        subcommand.add_argument("--description", help="Description of the verifier")
        subcommand.add_argument("--command", dest="verifier_program", nargs=argparse.REMAINDER,
                                help="Program and arguments in the container. Place this option last.")
    verifier_list = verifier_commands.add_parser("list", help="List registered verifiers and their bound tasks")
    verifier_list.add_argument("--json", action="store_true", help="Emit metadata as JSON")
    run = commands.add_parser("run", help="Run the Executor from a selected version")
    batch = commands.add_parser("run-batch", help="Run several Executor tasks in parallel")
    meta = commands.add_parser("meta", help="Generate a new version from a selected parent")
    verify = commands.add_parser("verify", help="Score a completed batch in separate Docker containers")
    verify.add_argument("--batch", type=Path, required=True)
    verify.add_argument("--verifiers", type=Path, help="Use legacy <workspace-name>/tests/verifier.py scripts from this directory")
    for command in (run, batch, meta):
        command.add_argument("--version", default=INITIAL)
        command.add_argument("--turns", type=int, default=16)
    for command in (run, meta):
        command.add_argument("--state-dir", type=Path)
        command.add_argument("--html", type=Path, help="Save the display as an HTML report")
        command.add_argument("--no-live", action="store_true", help="Run without opening the live dashboard")
    run_input = run.add_mutually_exclusive_group(required=True)
    run_input.add_argument("--workspace", help="Registered workspace for an ad hoc prompt")
    run_input.add_argument("--task", dest="registered_task", help="Run a registered task")
    run.add_argument("task", nargs="?", help="Prompt for --workspace")
    selection = batch.add_mutually_exclusive_group(required=True)
    selection.add_argument("--tasks", nargs="+", metavar="NAME", help="Registered task names in run order")
    selection.add_argument("--tasks-file", type=Path, help="UTF-8 JSON array of registered task names")
    batch.add_argument("--jobs", type=int, default=2, help="Maximum parallel tasks (default: 2)")
    batch.add_argument("--no-live", action="store_true", help="Run without the live batch dashboard")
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
        if args.command == "run":
            if args.registered_task:
                if args.task is not None:
                    parser.error("--task takes its prompt from the registered task.")
                selected, = resolve_tasks(PROJECT, [args.registered_task])
                args.workspace, args.task = selected["workspace"], selected["prompt"]
            elif not args.task:
                parser.error("--workspace requires a prompt.")
        if args.command == "task":
            if args.task_command == "list":
                records = list_tasks(PROJECT)
                if args.json:
                    print(json.dumps(records, ensure_ascii=False, indent=2))
                elif not records:
                    print("No registered tasks.")
                else:
                    for item in records:
                        print(f"{item['name']}  workspace={item['workspace']}  verifier={item['verifier']}")
                        print(f"  {item['prompt'].strip()}")
            else:
                prompt = args.prompt_file.read_text(encoding="utf-8-sig") if args.prompt_file else args.prompt
                record = save_task(PROJECT, args.name, prompt=prompt, workspace=args.workspace, verifier=args.verifier,
                                   edit=args.task_command == "edit", new_name=getattr(args, "new_name", None))
                print(record["name"])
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
                    print_registry(records, name_label="Workspace", binding_label="Tasks", binding_key="tasks")
            return
        if args.command == "verifier":
            from rsi_verifiers import list_verifiers, save_verifier

            if args.verifier_command == "list":
                records = list_verifiers(PROJECT)
                if args.json:
                    print(json.dumps(records, ensure_ascii=False, indent=2))
                elif not records:
                    print("No registered verifiers.")
                else:
                    print_registry(records, name_label="Verifier", binding_label="Tasks", binding_key="tasks")
            else:
                metadata = save_verifier(PROJECT, args.name, args.source, description=args.description,
                                         command=args.verifier_program, update=args.verifier_command == "update")
                print(f"{metadata['name']}  {metadata['revision']}")
            return
        if args.command == "run-batch":
            from rsi_agents.batch import run_batch
            from rsi_docker import DockerBackend
            from rsi_sandbox_runs import execute

            path = version_path(args.version)
            backend = DockerBackend(PROJECT)
            print(f"[Docker] {docker_engine_text(backend.info)}", file=sys.stderr, flush=True)
            options = {"execute": partial(execute, backend, path, args.version), "project": PROJECT,
                       "version": args.version, "cancel": backend.cancelled.set, "docker_info": backend.info}
            if args.no_live:
                index, completed = run_batch(args.tasks_file or args.tasks, args.jobs, args.turns, **options)
            else:
                from rsi_batch_view import BatchView

                with BatchView() as dashboard:
                    index, completed = run_batch(args.tasks_file or args.tasks, args.jobs, args.turns,
                                                 on_update=dashboard.update,
                                                 on_directories=dashboard.set_task_directories, **options)
            print(index)
            if not completed:
                parser.exit(1, "RSI: some batch tasks failed. See batch.json.\n")
            return
        if args.command == "verify":
            from rsi_docker import DockerBackend
            from rsi_sandbox_runs import verify_batch

            backend = DockerBackend(PROJECT)
            print(f"[Docker] {docker_engine_text(backend.info)}", file=sys.stderr, flush=True)
            def docker_progress(task, state):
                print(f"[{task}] [Docker] {docker_status_text(state)}", file=sys.stderr, flush=True)

            report, results = verify_batch(backend, args.batch, args.verifiers, on_docker=docker_progress)
            for item in results:
                details = f"{item['score']:.3f}" if item["status"] == "scored" else item.get("error", item["status"])
                print(f"{item['id']}  {details}", file=sys.stderr)
            print(report)
            if any(item["status"] != "scored" for item in results):
                parser.exit(1, "RSI: some tasks could not be scored. See scores.json.\n")
            return
        if args.html and args.html.exists():
            raise FileExistsError(f"HTML output already exists: {args.html}")
        if args.command == "view" and args.html and args.html.resolve() == args.trace.resolve():
            raise ValueError("Use separate paths for the trace and HTML output.")
        replay = args.command == "view"
        live = not replay and not args.no_live
        display = RunDisplay(args.html, replay=replay, meta=args.command == "meta", collect_html=live)
        if replay:
            title = f"轨迹回放 · {args.trace.name}"
        else:
            role = "Executor" if args.command == "run" else "Meta-Agent"
            title = f"{role} · {args.version}"
        if live:
            from rsi_batch_view import RunView

            heading = args.workspace if args.command == "run" else f"{args.version} → {args.out}"
            with RunView(title, args.version, heading, display) as view:
                display.finish(run_version(args, display, view))
        else:
            try:
                if replay:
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
