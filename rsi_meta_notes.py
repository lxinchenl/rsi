"""The project's chronological Markdown notebook for completed Meta runs."""

import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from rsi_docker import checked_tree
from rsi_workspaces import _retry_windows


NOTE_FILE = "meta-notes.md"
NOTES_TURNS = 5
SECTION = re.compile(r"^## (.+)$", re.MULTILINE)
RUN_ID = re.compile(r"^<!-- rsi-run: ([^\n]+) -->$", re.MULTILINE)
EMPTY_NOTE = """# Meta 实验笔记

## initial

起始版本。基线结果和证据随实验记录补充。

## Summary

待更新。
"""


def note_sections(text):
    matches = list(SECTION.finditer(text))
    sections = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append((match[1], text[match.end():end].strip(), match.start()))
    return sections


def append_note(text, title, run_id, body):
    _, _, offset = note_sections(text)[-1]
    entry = f"## {title}\n\n<!-- rsi-run: {run_id} -->\n\n{body.strip()}\n\n"
    return text[:offset].rstrip() + "\n\n" + entry + text[offset:]


def validate_update(previous, updated, title, run_id):
    def identities(sections):
        result = []
        for name, body, _ in sections:
            markers = RUN_ID.findall(body)
            if len(markers) > 1 or not RUN_ID.sub("", body).strip():
                raise ValueError(f"Notebook section is empty or has duplicate run markers: {name}")
            result.append((name, markers[0] if markers else None))
        return result

    old = identities(note_sections(previous))
    new = identities(note_sections(updated))
    if not old or old[0] != ("initial", None) or old[-1] != ("Summary", None):
        raise ValueError("Notebook must begin with initial and end with Summary.")
    if new != [*old[:-1], (title, run_id), old[-1]]:
        raise ValueError("Notebook must retain all historical sections and add this run before Summary.")


def save_notes(path, text):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                                prefix=".meta-notes-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text.rstrip() + "\n")
        _retry_windows(temporary.replace, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_notes(project):
    path = project / NOTE_FILE
    if path.exists():
        checked_tree(path)
        return path.read_text(encoding="utf-8-sig")

    records = {}
    sources = [*sorted((project / "candidates").glob("*/meta-memory.json")),
               *sorted((project / "traces").glob("round_*_meta_*.memory.json"))]
    for source in sources:
        checked_tree(source)
        data = json.loads(source.read_text(encoding="utf-8-sig"))
        records[data["trace"]] = data
    text = EMPTY_NOTE
    # Trace stems end in a timestamp. The round number can go back on a new branch.
    for run_id, data in sorted(records.items(), key=lambda pair: pair[0].rsplit("_", 1)[-1]):
        title = f"{data['parent']} -> {data['version']}"
        body = re.sub(r"^##(?= )", "###", data["text"].strip(), flags=re.MULTILINE)
        text = append_note(text, title, run_id, body)
    if records:
        text = text.replace("待更新。", "已迁入旧版跨代记忆。后续在每轮优化结束后更新跨轮判断。")
    save_notes(path, text)
    return text
