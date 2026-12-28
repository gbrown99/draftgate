"""Numbers every change in a patch, so the reviewer can't leave one out."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import groupby
from typing import NamedTuple

# A longer change is cut into several. In a big one, a single odd line is easy to miss.
CHANGE_LINES = 40
CHANGE_CHARACTERS = 4_000
# How many unchanged lines to show around a change. Git itself shows 3.
CONTEXT_LINES = 10

_HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# Lines above the first hunk that change something themselves.
_FILE_CHANGES = (
    "old mode ",
    "new mode ",
    "new file mode ",
    "deleted file mode ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "Binary files ",
    "GIT binary patch",
)


class DamagedPatchError(ValueError):
    """Git would refuse this patch, or leave part of it out."""

    def __init__(self) -> None:
        super().__init__(
            "The patch is damaged. The line counts in its @@ lines don't match what's below them."
        )


@dataclass(frozen=True)
class PatchChange:
    """Added and removed lines that belong together, and the unchanged lines around them."""

    number: int
    file: str
    line: int
    old_file: str
    old_line: int
    hunk: str
    code: str
    before: str
    after: str

    @property
    def removed_lines(self) -> range:
        """The numbers that its removed lines had before the patch."""
        count = sum(line.startswith("-") for line in self.code.split("\n"))
        return range(self.old_line, self.old_line + count)


class _Line(NamedTuple):
    number: int
    old_number: int
    text: str
    is_change: bool


@dataclass
class _Hunk:
    header: str
    lines: list[_Line] = field(default_factory=list)


@dataclass
class _FileDiff:
    header: list[str]
    hunks: list[_Hunk] = field(default_factory=list)

    @property
    def name(self) -> str:
        """The new name, or the old one if the file was deleted."""
        name = (
            self._name_after("+++ ") or self._name_after("--- ") or self._name_after("rename to ")
        )
        return name or _without_prefix(re.split(r' (?="?b/)', self.header[0])[-1])

    @property
    def old_name(self) -> str:
        """The name before the patch. Empty if the file is new."""
        return self._name_after("--- ")

    def _name_after(self, start: str) -> str:
        for line in self.header:
            if line.startswith(start) and "/dev/null" not in line:
                return _without_prefix(line.removeprefix(start).split("\t")[0])
        return ""

    @property
    def own_changes(self) -> _Hunk:
        """A new name, new permissions and so on. A new file's text speaks for itself."""
        lines = [line.strip() for line in self.header if line.startswith(_FILE_CHANGES)]
        if self.hunks and lines in (["new file mode 100644"], ["deleted file mode 100644"]):
            lines = []
        return _Hunk(header="", lines=[_Line(0, 0, line, True) for line in lines])


def find_changes(patch_text: str) -> list[PatchChange]:
    changes: list[PatchChange] = []
    for file in _read_files(patch_text):
        for hunk in (file.own_changes, *file.hunks):
            groups = [list(group) for _, group in groupby(hunk.lines, key=lambda x: x.is_change)]
            for index, group in enumerate(groups):
                if not group[0].is_change:
                    continue
                before = groups[index - 1][-CONTEXT_LINES:] if index else []
                after = groups[-1][:CONTEXT_LINES] if index == len(groups) - 2 else []
                pieces = _cut(group)
                for piece in pieces:
                    changes.append(
                        PatchChange(
                            number=len(changes) + 1,
                            file=file.name,
                            line=piece[0].number,
                            old_file=file.old_name,
                            old_line=piece[0].old_number,
                            hunk=hunk.header,
                            code=_join(piece),
                            before=_join(before) if piece is pieces[0] else "",
                            after=_join(after) if piece is pieces[-1] else "",
                        )
                    )
    return changes


def split_into_parts(
    changes: list[PatchChange], *, most_changes: int, most_characters: int
) -> list[list[PatchChange]]:
    """Group the changes of a long patch, preferably with whole files together."""
    parts: list[list[PatchChange]] = [[]]
    size = 0
    for change in changes:
        length = len(change.before) + len(change.code) + len(change.after)
        part = parts[-1]
        is_full = len(part) == most_changes or size + length > most_characters
        is_half_full = len(part) > most_changes // 2 or size > most_characters // 2
        if part and (is_full or (is_half_full and part[-1].file != change.file)):
            parts.append([])
            size = 0
        parts[-1].append(change)
        size += length
    return parts


def show_changes(changes: list[PatchChange]) -> str:
    """The changes as a diff, with each one's number above it."""
    shown: list[str] = []
    file = hunk = ""
    for change in changes:
        if change.file != file:
            shown.append(f"diff --git a/{change.file} b/{change.file}")
            hunk = ""
        if change.hunk != hunk:
            shown.append(change.hunk)
        file, hunk = change.file, change.hunk
        shown += [change.before, f"[change {change.number}]", change.code, change.after]
    return "\n".join(text for text in shown if text)


def _read_files(patch_text: str) -> list[_FileDiff]:
    files: list[_FileDiff] = []
    lines = patch_text.split("\n")
    position = 0
    while position < len(lines):
        text = lines[position]
        position += 1
        if text.startswith("@@"):
            header = _HUNK_HEADER.match(text)
            if header is None or not files:
                raise DamagedPatchError
            hunk, position = _read_hunk(lines, position, header)
            files[-1].hunks.append(hunk)
        elif text.startswith("diff --git ") or (
            text.startswith("--- ") and (not files or files[-1].hunks)
        ):
            files.append(_FileDiff(header=[text]))
        elif files and not files[-1].hunks:
            files[-1].header.append(text)
    return files


def _read_hunk(lines: list[str], position: int, header: re.Match[str]) -> tuple[_Hunk, int]:
    """Read as many lines as the header says, like Git does.

    The first characters of a line aren't enough to go by. A removed line that starts with
    two dashes looks just like the header of a new file.
    """
    hunk = _Hunk(header=header.string.strip())
    old_number, old_left = int(header[1]), int(header[2] or 1)
    number, new_left = int(header[3]), int(header[4] or 1)
    while position < len(lines):
        text = lines[position]
        is_added, is_removed = text.startswith("+"), text.startswith("-")
        if text.startswith("\\") and hunk.lines:
            # "\ No newline at end of file" belongs to the line above it.
            last = hunk.lines.pop()
            hunk.lines.append(last._replace(text=f"{last.text}\n{text}"))
        elif old_left <= 0 and new_left <= 0:
            break
        elif is_added or is_removed or text.startswith(" ") or not text.strip():
            hunk.lines.append(_Line(number, old_number, text, is_added or is_removed))
            if not is_added:
                old_number, old_left = old_number + 1, old_left - 1
            if not is_removed:
                number, new_left = number + 1, new_left - 1
        else:
            raise DamagedPatchError
        position += 1

    next_text = lines[position].rstrip() if position < len(lines) else ""
    # Mailed patches end with a line that only has two dashes in it.
    has_more = next_text.startswith(("+", "-", " ")) and next_text != "--"
    if old_left or new_left or (has_more and not next_text.startswith("--- ")):
        raise DamagedPatchError
    return hunk, position


def _cut(lines: list[_Line]) -> list[list[_Line]]:
    pieces: list[list[_Line]] = [[]]
    size = 0
    for line in lines:
        for start in range(0, len(line.text), CHANGE_CHARACTERS):
            text = line.text[start : start + CHANGE_CHARACTERS]
            if len(pieces[-1]) == CHANGE_LINES or size + len(text) > CHANGE_CHARACTERS:
                pieces.append([])
                size = 0
            pieces[-1].append(line._replace(text=text))
            size += len(text)
    return [piece for piece in pieces if piece]


def _join(lines: Iterable[_Line]) -> str:
    return "\n".join(line.text for line in lines)


def _without_prefix(name: str) -> str:
    """Git writes a name as a/name or b/name.

    Unusual ones are in quotes, with each byte that isn't plain text as an octal number.
    """
    name = name.strip()
    if name.startswith('"'):
        text = name.strip('"').encode().decode("unicode_escape")
        name = text.encode("latin-1", "replace").decode("utf-8", "replace")
    return name[2:] if name.startswith(("a/", "b/")) else name
