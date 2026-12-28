"""Unpacks an uploaded repository without trusting it, and checks patches.

Nothing in the ZIP is ever run. Anything that looks unsafe stops the upload.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from fastapi import UploadFile

from app.config import Settings
from app.services.patch_changes import DamagedPatchError, PatchChange, find_changes


class RepositoryIntakeError(ValueError):
    """The upload was refused. The message is safe to show to people."""


@dataclass(frozen=True)
class RepositorySnapshot:
    sha256: str
    file_count: int
    extracted_bytes: int
    context_characters: int
    tree: str
    context: str


_IGNORED_DIRECTORIES = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "vendor",
}
_NESTED_ARCHIVE_SUFFIXES = {
    ".7z",
    ".bz2",
    ".gz",
    ".rar",
    ".tar",
    ".tgz",
    ".xz",
    ".zip",
}
_DEPENDENCY_FILENAMES = {
    "cargo.toml",
    "composer.json",
    "environment.yml",
    "gemfile",
    "go.mod",
    "package-lock.json",
    "package.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "pom.xml",
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "uv.lock",
    "yarn.lock",
}
_SOURCE_SUFFIXES = {
    ".cs",
    ".go",
    ".java",
    ".js",
    ".jsx",
    ".php",
    ".py",
    ".rb",
    ".rs",
    ".ts",
    ".tsx",
}
_SECRET_FILENAMES = {
    ".env",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
}
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
)
_ISSUE_STOPWORDS = {
    "about",
    "after",
    "before",
    "could",
    "feature",
    "from",
    "have",
    "into",
    "issue",
    "should",
    "that",
    "their",
    "there",
    "this",
    "want",
    "with",
}


async def save_upload(
    upload: UploadFile,
    destination: Path,
    *,
    maximum_bytes: int,
) -> tuple[int, str]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    try:
        with destination.open("wb") as output:
            while chunk := await upload.read(1024 * 1024):
                total += len(chunk)
                if total > maximum_bytes:
                    raise RepositoryIntakeError(
                        f"The ZIP exceeds the {maximum_bytes // (1024 * 1024)} MiB upload limit."
                    )
                digest.update(chunk)
                output.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await upload.close()

    if total == 0:
        destination.unlink(missing_ok=True)
        raise RepositoryIntakeError("The uploaded ZIP is empty.")
    return total, digest.hexdigest()


def prepare_repository(
    archive_path: Path,
    repository_root: Path,
    *,
    archive_name: str,
    issue_text: str,
    constraints_text: str,
    settings: Settings,
) -> RepositorySnapshot:
    if not zipfile.is_zipfile(archive_path):
        raise RepositoryIntakeError("Upload a valid ZIP archive.")
    repository_root.mkdir(parents=True, exist_ok=False)

    extracted_bytes = 0
    file_count = 0
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = archive.infolist()
            if len(members) > settings.planning_max_files * 2:
                raise RepositoryIntakeError("The ZIP contains too many entries.")

            validated: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
            seen_member_paths: set[str] = set()
            for member in members:
                relative = _validated_member_path(member)
                normalized_key = relative.as_posix().casefold()
                if normalized_key in seen_member_paths:
                    raise RepositoryIntakeError(
                        f"The ZIP contains a duplicate path: {relative.as_posix()}"
                    )
                seen_member_paths.add(normalized_key)
                if member.is_dir():
                    validated.append((member, relative))
                    continue
                if any(part.casefold() in _IGNORED_DIRECTORIES for part in relative.parts):
                    continue
                if relative.suffix.casefold() in _NESTED_ARCHIVE_SUFFIXES:
                    raise RepositoryIntakeError(
                        f"Nested archives are not accepted: {relative.as_posix()}"
                    )
                if member.file_size > settings.planning_max_file_bytes:
                    raise RepositoryIntakeError(
                        f"A file exceeds the per-file limit: {relative.as_posix()}"
                    )
                if member.compress_size and member.file_size / member.compress_size > 100:
                    raise RepositoryIntakeError(
                        f"A suspicious compression ratio was detected: {relative.as_posix()}"
                    )
                file_count += 1
                extracted_bytes += member.file_size
                if file_count > settings.planning_max_files:
                    raise RepositoryIntakeError("The repository contains too many files.")
                if extracted_bytes > settings.planning_extract_max_bytes:
                    raise RepositoryIntakeError("The extracted repository is too large.")
                validated.append((member, relative))

            if file_count == 0:
                raise RepositoryIntakeError("The ZIP does not contain repository files.")

            for member, relative in _without_wrapper_folder(validated, archive_name):
                target = repository_root.joinpath(*relative.parts)
                _ensure_inside(repository_root, target)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("wb") as output:
                    _copy_member(source, output, member.file_size)

        tree, context = build_repository_context(
            repository_root,
            issue_text=issue_text,
            constraints_text=constraints_text,
            maximum_characters=settings.repository_context_characters,
        )
    except Exception:
        shutil.rmtree(repository_root, ignore_errors=True)
        raise

    return RepositorySnapshot(
        sha256=_sha256_file(archive_path),
        file_count=file_count,
        extracted_bytes=extracted_bytes,
        context_characters=len(context),
        tree=tree,
        context=context,
    )


def _without_wrapper_folder(
    members: list[tuple[zipfile.ZipInfo, PurePosixPath]],
    archive_name: str,
) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    """Drop an outer folder named after the ZIP, like the one in GitHub's downloads.

    Otherwise the plan would cite my-app-main/app.py while a patch says app.py.
    """
    folders = {path.parts[0] for _, path in members}
    wrapper = folders.pop()
    # Downloading the same ZIP twice gives "my-app-main (1).zip", so only the start counts.
    if folders or not PurePosixPath(archive_name).stem.startswith(wrapper):
        return members
    return [(member, path.relative_to(wrapper)) for member, path in members if len(path.parts) > 1]


def _validated_member_path(member: zipfile.ZipInfo) -> PurePosixPath:
    if member.flag_bits & 0x1:
        raise RepositoryIntakeError("Encrypted ZIP entries are not accepted.")
    normalized = member.filename.replace("\\", "/")
    if "\x00" in normalized or normalized.startswith("/"):
        raise RepositoryIntakeError("The ZIP contains an unsafe path.")
    path = PurePosixPath(normalized)
    if not path.parts or any(_is_unsafe_name(part) for part in path.parts):
        raise RepositoryIntakeError("The ZIP contains an unsafe path.")
    if stat.S_ISLNK(member.external_attr >> 16):
        raise RepositoryIntakeError("Symbolic links are not accepted in repository ZIPs.")
    return path


def _is_unsafe_name(name: str) -> bool:
    """Names that go up a folder, or that Windows would read as something else.

    On Windows a colon means a drive or a hidden stream inside a file, and dots and
    spaces at the end of a name are dropped, so "..  " would become "..".
    """
    return ":" in name or name != name.rstrip(". ")


def _ensure_inside(root: Path, target: Path) -> None:
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError as error:
        raise RepositoryIntakeError("The ZIP contains a path outside its repository.") from error


def _copy_member(source: BinaryIO, output: BinaryIO, expected_size: int) -> None:
    total = 0
    while chunk := source.read(1024 * 1024):
        total += len(chunk)
        if total > expected_size:
            raise RepositoryIntakeError("A ZIP entry expanded beyond its declared size.")
        output.write(chunk)
    if total != expected_size:
        raise RepositoryIntakeError("A ZIP entry did not match its declared size.")


def build_repository_context(
    repository_root: Path,
    *,
    issue_text: str,
    constraints_text: str,
    maximum_characters: int,
) -> tuple[str, str]:
    """Return the file tree, and the text that shows the repository to a model."""
    files = {
        path.relative_to(repository_root).as_posix(): path
        for path in repository_root.rglob("*")
        if path.is_file()
    }
    files = dict(sorted(files.items()))
    tree = "\n".join(f"{name} ({path.stat().st_size} bytes)" for name, path in files.items())
    tree_limit = min(40_000, max(5_000, maximum_characters // 3))
    shown_tree = tree
    if len(tree) > tree_limit:
        shown_tree = tree[:tree_limit] + "\n[repository tree truncated]"

    context = "\n".join(
        [
            "# Planning request",
            issue_text.strip(),
            "\n# User constraints",
            constraints_text.strip() or "No additional constraints supplied.",
            "\n# Repository tree",
            shown_tree,
            "\n# Selected repository files",
        ]
    )
    for name, content in _most_relevant_files(files, issue_text):
        numbered = "\n".join(
            f"{number:>6}: {line}"
            for number, line in enumerate(content[:12_000].splitlines(), start=1)
        )
        section = f"\n\n## {name}\n```text\n{numbered}\n```"
        space_left = maximum_characters - len(context)
        if len(section) > space_left:
            if space_left > 300:
                context += section[:space_left] + "\n[context truncated]"
            break
        context += section
    return tree, context


def show_code_around(
    repository_root: Path,
    part: list[PatchChange],
    changes: list[PatchChange],
    *,
    maximum_characters: int,
) -> str:
    """The files that one part of a patch changes, as they were before, with line numbers.

    Lines that the patch removes have a minus in front of them. If the files are too long,
    only the lines around this part's changes are shown.
    """
    places: dict[str, list[int]] = {}
    for change in part:
        if change.old_file and change.old_line:
            places.setdefault(change.old_file, []).append(change.old_line)
    removed: dict[str, set[int]] = {}
    for change in changes:
        removed.setdefault(change.old_file, set()).update(change.removed_lines)
    code = ""
    for reach in (None, 80, 20):
        code = "\n\n".join(
            f"## {name}\n{_numbered_lines(text, around, reach, removed[name])}"
            for name, around in places.items()
            if (text := _read_repository_file(repository_root, name))
        )
        if len(code) <= maximum_characters:
            return code
    return code[:maximum_characters] + "\n[the rest was left out]"


def _numbered_lines(text: str, around: list[int], reach: int | None, removed: set[int]) -> str:
    shown = []
    last = 0
    for number, line in enumerate(text.split("\n"), start=1):
        if reach is None or any(abs(number - place) <= reach for place in around):
            if number != last + 1:
                shown.append("   ...")
            mark = "-" if number in removed else " "
            shown.append(f"{mark}{number:>5}: {line.rstrip()[:500]}")
            last = number
    return "\n".join(shown)


def _read_repository_file(repository_root: Path, name: str) -> str | None:
    root = repository_root.resolve()
    path = (root / name).resolve()
    return _read_text(path) if path.is_relative_to(root) and path.is_file() else None


def _most_relevant_files(files: dict[str, Path], issue_text: str) -> list[tuple[str, str]]:
    """Pick up to 16 files: the README, dependency lists, and whatever the issue mentions.

    Every file is also checked for credentials here, whether or not it gets picked.
    """
    issue_terms = {
        term.casefold() for term in re.findall(r"[A-Za-z_][A-Za-z0-9_-]{2,}", issue_text)
    } - _ISSUE_STOPWORDS
    secret_files = []
    candidates: list[tuple[int, str, str]] = []
    for name, path in files.items():
        filename = path.name.casefold()
        content = _read_text(path)
        if filename in _SECRET_FILENAMES or (content and scan_text_for_secrets(content)):
            secret_files.append(name)
            continue
        if content is None:
            continue
        score = 0
        if filename.startswith("readme"):
            score += 10_000
        if filename in _DEPENDENCY_FILENAMES or filename.startswith("requirements"):
            score += 8_000
        if path.suffix.casefold() in _SOURCE_SUFFIXES:
            score += 20
        content = content[: 256 * 1024]
        lower_content = content.casefold()
        score += sum(120 for term in issue_terms if term in name.casefold())
        score += min(400, sum(8 for term in issue_terms if term in lower_content))
        candidates.append((score, name, content))

    if secret_files:
        raise RepositoryIntakeError(
            "Potential credentials or private keys were detected. Remove them before upload: "
            + ", ".join(secret_files[:10])
        )
    candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
    return [(name, content) for _, name, content in candidates[:16]]


def scan_text_for_secrets(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def validate_patch_text(patch_text: str) -> list[str]:
    errors: list[str] = []
    unsafe_paths: dict[str, None] = {}  # a dict, so each path is only reported once
    if not patch_text.strip():
        return ["The patch is empty."]
    if "diff --git " not in patch_text:
        errors.append("The artifact is not a Git unified diff.")
    else:
        try:
            if not find_changes(patch_text):
                errors.append("The patch doesn't change anything.")
        except DamagedPatchError as error:
            errors.append(str(error))
    for line in patch_text.splitlines():
        raw_paths: list[str] = []
        if line.startswith(("--- ", "+++ ")):
            raw_paths.append(line[4:].split("\t", 1)[0].strip())
        elif line.startswith("diff --git "):
            try:
                raw_paths.extend(shlex.split(line[len("diff --git ") :]))
            except ValueError:
                errors.append("The patch contains an invalid diff header.")
        elif line.startswith(("rename from ", "rename to ")):
            raw_paths.append(line.split(" ", 2)[-1].strip())

        for raw_path in raw_paths:
            if _unsafe_patch_path(raw_path):
                unsafe_paths[raw_path.removeprefix("a/").removeprefix("b/")] = None
    if unsafe_paths:
        errors.append(f"The patch contains an unsafe path: {', '.join(unsafe_paths)}.")
    if scan_text_for_secrets(patch_text):
        errors.append("The patch appears to contain a credential or private key.")
    return errors


def _unsafe_patch_path(raw_path: str) -> bool:
    if raw_path == "/dev/null":
        return False
    try:
        parsed = shlex.split(raw_path)[0] if raw_path.startswith(('"', "'")) else raw_path
    except (ValueError, IndexError):
        return True
    normalized = parsed[2:] if parsed.startswith(("a/", "b/")) else parsed
    path = PurePosixPath(normalized.replace("\\", "/"))
    return (
        not normalized
        or normalized.startswith("/")
        or not path.parts
        or ":" in path.parts[0]
        or ".." in path.parts
        or path.parts[0].casefold() == ".git"
    )


def _read_text(path: Path) -> str | None:
    """The file as text, or None if it looks like a binary file."""
    data = path.read_bytes()
    return None if b"\x00" in data else data.decode("utf-8", errors="replace")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
