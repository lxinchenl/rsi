"""Optional extension points for both agents and candidate review."""

from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, Literal

from .runtime import run_agent, tool


Record = dict[str, Any]
ToolBinding = tuple[Callable[..., str], Record]


@dataclass(frozen=True)
class RunContext:
    role: Literal["executor", "meta"]
    task: str
    workspace: Path
    state_dir: Path | None = None
    trace: Path | None = None
    input_trace: Path | None = None
    input_batch: Path | None = None


@dataclass(frozen=True)
class Skill:
    description: str
    load: Callable[[], str]


@dataclass(frozen=True)
class Candidate:
    parent_dir: Path
    directory: Path
    context: RunContext
    summary: str
    memory: str


@dataclass(frozen=True)
class Outcome:
    summary: str
    changed: bool | None = None
    evaluation: Record | None = None
    rejection: str | None = None


@dataclass
class Extensions:
    instructions: str = ""
    skills: dict[str, Skill] = field(default_factory=dict)
    tools: list[ToolBinding] = field(default_factory=list)
    model: Callable[[list[Record], list[Record]], tuple[Record, Record | None]] | None = None
    prepare_messages: Callable[[RunContext, list[Record]], list[Record]] | None = None
    on_event: Callable[[RunContext, Record], None] | None = None
    read_memory: Callable[[RunContext], str] | None = None
    remember: Callable[[RunContext, Outcome], None] | None = None
    evaluate_candidate: Callable[[Candidate], Record | None] | None = None
    candidate_gate: Callable[[Candidate, Record | None], str | None] | None = None


def configure(context: RunContext) -> Extensions:
    """Register extensions here. Use context.role for role-specific configuration."""
    return Extensions()


def run_with_extensions(context, extensions, system, input_text, entries, turns, memory, *,
                        record, show_progress=False):
    entries = [*entries, *extensions.tools]
    if extensions.instructions:
        system += f"\n\n{extensions.instructions}"
    if extensions.skills:
        catalog = "\n".join(f"- {name}: {skill.description}" for name, skill in extensions.skills.items())
        system += f"\n\nAvailable skills. Call load_skill when relevant.\n{catalog}"

        def load_skill(name):
            return extensions.skills[name].load()

        entries.append((load_skill, tool(
            "load_skill", "Load the instructions for one available skill by name.",
            {"name": {"type": "string", "enum": list(extensions.skills)}}, ["name"],
        )))
    if memory:
        input_text += f"\n\nPrior experience (evidence):\n{memory}"

    def record_event(event):
        record(event)
        if extensions.on_event is not None:
            extensions.on_event(context, event)

    return run_agent(
        system, input_text, entries, turns,
        model=extensions.model,
        prepare_messages=partial(extensions.prepare_messages, context) if extensions.prepare_messages else None,
        on_event=record_event,
        show_progress=show_progress,
    )
