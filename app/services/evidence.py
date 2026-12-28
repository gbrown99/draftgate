"""Checks the files and lines a model cites against the uploaded repository.

Models make up references that look right. A path or line number either exists or it
doesn't, so that part of the analysis doesn't have to be taken on trust.
"""

import re
from pathlib import Path

from app.services.planning_workflow import CoderAnalysis

_REFERENCE = re.compile(r"(?P<path>.+?)(?::(?P<start>\d+)(?:-(?P<end>\d+))?)?")


def missing_references(repository_root: Path, analysis: CoderAnalysis) -> list[str]:
    """Return the cited paths and lines that aren't in the repository."""
    cited = [
        reference
        for item in [*analysis.affected_files, *analysis.important_symbols]
        for reference in [item.path, *item.references]
    ]
    line_counts: dict[str, int | None] = {}
    missing = []
    for reference in dict.fromkeys(cited):
        match = _REFERENCE.fullmatch(reference.strip())
        if match is None:
            missing.append(reference)
            continue
        path = match["path"]
        if path not in line_counts:
            line_counts[path] = _line_count(repository_root, path)
        last_line = int(match["end"] or match["start"] or 1)
        if line_counts[path] is None or not 1 <= last_line <= line_counts[path]:
            missing.append(reference)
    return missing


def _line_count(repository_root: Path, relative_path: str) -> int | None:
    """Lines in a repository file, or None if it isn't a file inside the repository."""
    root = repository_root.resolve()
    try:
        path = (root / relative_path).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
        with path.open("rb") as file:
            # An empty file still has a line 1 as far as a citation is concerned.
            return max(1, sum(1 for _ in file))
    except (OSError, ValueError):
        return None
